"""
Retrieving matching documents for question an create summary text
"""

import asyncio
import logging
from math import ceil

import aiohttp
from asgiref.sync import sync_to_async
from django.conf import settings

from integreat_chat.search.services.search import SearchService
from integreat_chat.search.utils.search_request import SearchRequest
from integreat_chat.search.utils.search_response import Document
from integreat_chat.translate.services.language import LanguageService

from ..static.messages import Messages
from ..static.prompts import Prompts
from ..utils.rag_request import RagRequest
from ..utils.rag_response import RagResponse, ResponseType
from .llmapi import LlmApiClient, LlmMessage, LlmPrompt, LlmResponse

LOGGER = logging.getLogger("django")


class AnswerService:
    """
    Service for providing summary answers to question-like messages.
    """

    def __init__(self, rag_request: RagRequest) -> None:
        """
        param region: Integreat CMS region slug
        param language: Integreat CMS language slug
        """
        self.rag_request = rag_request
        self.language = rag_request.last_message.use_language
        self.region = rag_request.region
        self.llm_model_name = settings.RAG_MODEL
        self.llm_api = LlmApiClient()
        self.shallow_search = False

    async def message_requires_context(self, session: aiohttp.ClientSession) -> bool:
        """
        Check if the last message is a standalone message or requires context of previous messages
        """
        prompt = Prompts.CONTEXT_CHECK.format(self.rag_request.last_message.translated_message)
        response = await self.llm_api.simple_prompt(session, prompt)
        return response.startswith("yes")

    def prepare_request_human_prompt(self) -> LlmPrompt:
        """
        Prepare prompt for checking if a human ist requested
        """
        return LlmPrompt(settings.RAG_RELEVANCE_CHECK_MODEL, [
            LlmMessage(Prompts.HUMAN_REQUEST_CHECK.format(
                self.rag_request.last_message.translated_message
            ), "user")
        ])

    def prepare_summarize_prompt(self, num_messages: int) -> LlmPrompt:
        """
        Prepare prompt for message summary
        """
        prompt_text = Prompts.SUMMARIZE_MESSAGE.replace(
            "LANG_CODE",
            str(self.rag_request.last_message.use_language),
        ).replace(
            "MESSAGES",
            "---\n".join([message.translated_message for message in self.rag_request.messages[-num_messages:]])
        )
        return LlmPrompt(settings.RAG_RELEVANCE_CHECK_MODEL,
            [LlmMessage(prompt_text, role="system")]
        )

    def prepare_accept_message_prompt(self, num_messages: int) -> LlmPrompt:
        """
        Prepare prompt for checking if a human ist requested
        """
        return LlmPrompt(settings.RAG_RELEVANCE_CHECK_MODEL,
            [LlmMessage(Prompts.CHECK_QUESTION, role="system")] +
            self.rag_request.messages[-num_messages:]
        )

    async def check_message_parallelized(
        self, session: aiohttp.ClientSession, num_messages: int
    ) -> tuple[bool, str, bool]:
        """
        Check if a chat message is a question

        :return: request human, summarized message, accept_message
        """
        tasks = [
            asyncio.create_task(self.llm_api.chat_prompt(
                session, self.prepare_request_human_prompt()
            )),
            asyncio.create_task(self.llm_api.chat_prompt(
                session, self.prepare_summarize_prompt(num_messages)
            )),
            asyncio.create_task(self.llm_api.chat_prompt(
                session, self.prepare_accept_message_prompt(num_messages)
            )),
        ]
        LOGGER.debug("Sent HUMAN_REQUEST_CHECK / SUMMARIZE_MESSAGE / CHECK_QUESTION")
        llmresponses = await asyncio.gather(*tasks)
        LOGGER.debug("Gathered check responses")
        return (
            str(LlmResponse(llmresponses[0])).lower().startswith("yes"),
            str(LlmResponse(llmresponses[1])),
            str(LlmResponse(llmresponses[2])).lower().startswith("yes"),
        )

    async def skip_rag_answer(
        self,
        session: aiohttp.ClientSession,
        language_service: LanguageService,
    ) -> RagResponse | bool:
        """
        Check if a chat message is a question

        :param message: a user message
        :return: answer message if no further processing is required, else False
        """
        num_messages = (
            settings.RAG_CONTEXT_LENGTH
            if await self.message_requires_context(session)
            else 1
        )
        LOGGER.debug("Using the last %s messages.", num_messages)
        request_human, summary, accept_message = await self.check_message_parallelized(
            session, num_messages
        )
        automatic_answer = True
        if request_human and settings.INTEGREAT_REGIONS[self.region]["human_counseling"]:
            automatic_answer = False
            message = Messages.TALK_TO_HUMAN
            response_type = ResponseType.HUMAN
        else:
            if accept_message:
                # When the caller fixed a specific search term (e.g. a
                # bescheidcheck counseling type maps to a canonical phrase
                # rather than the generated question), keep it. Otherwise
                # use the LLM's summary of the last message as the search
                # term (existing behavior).
                if not getattr(self.rag_request, "pinned_search_term", False):
                    self.rag_request.search_term = summary
                    LOGGER.debug("Message requires response. search_term=%r", summary)
                else:
                    LOGGER.debug(
                        "Message requires response. Using pinned search_term=%r "
                        "(ignoring summary=%r).",
                        self.rag_request.search_term,
                        summary,
                    )
                return False
            message = Messages.NOT_QUESTION
            response_type = ResponseType.NO_QUESTION
            LOGGER.debug("Message does not require response.")
        return RagResponse(
            [],
            self.rag_request,
            await language_service.translate_message(
                "en", self.language, message, session=session
            ),
            automatic_answer,
            response_type,
        )

    async def get_documents(self, session: aiohttp.ClientSession) -> list:
        """
        Retrieve documents for RAG
        """
        LOGGER.debug("Retrieving documents for: %s", self.rag_request.search_term)
        search_request = SearchRequest(
            {
                "message": str(self.rag_request.search_term),
                "language": self.rag_request.last_message.use_language,
                "region": self.rag_request.region
            },
            True
        )
        await search_request.prepare(session=session)
        search = SearchService(search_request, deduplicate_results=True)
        search_response = await sync_to_async(
            search.search_documents, thread_sensitive=False
        )(
            settings.RAG_MAX_PAGES * 4,
            settings.RAG_SCORE_THRESHOLD,
        )
        documents = search_response.documents
        batches = ceil(len(documents)/3)
        filtered_documents = []
        for batch in range(batches):
            filtered_documents += await self.filter_documents(
                session, documents[batch*3:batch*3+3]
            )
            relevant_docs = self.count_relevant_documents(filtered_documents)
            if (relevant_docs > 1 and batch == 0) or (relevant_docs >= 1 and batch > 0):
                break
        if not self.count_relevant_documents(documents) and not self.shallow_search:
            self.rag_request.search_term = await self.llm_api.simple_prompt(
                session,
                Prompts.SHALLOW_SEARCH.format(
                    self.rag_request.last_message.use_language,
                    self.rag_request.search_term
                )
            )
            LOGGER.debug(
                "No documents found, trying shallow search: %s.",
                self.rag_request.search_term
            )
            self.shallow_search = True
            return await self.get_documents(session)
        LOGGER.debug("Retrieved %s documents.", len(filtered_documents))
        return filtered_documents

    def count_relevant_documents(self, documents: list) -> int:
        """
        Count the number of relevant documents in the list.

        :param documents: list of documents with relevance check performed
        :return: number of relevant documents
        """
        relevant_docs = 0
        for document in documents:
            if document.include_in_answer:
                relevant_docs += 1
        return relevant_docs

    async def filter_documents(
        self, session: aiohttp.ClientSession, documents: list
    ) -> list:
        """
        Filter documents by checking for relevance

        :param search_results: results/hits coming from search index
        :return: filtered list of documents
        """
        if settings.RAG_RELEVANCE_CHECK:
            documents = await self.check_documents_relevance(
                session, str(self.rag_request.search_term), documents
            )
        return documents

    def format_context(self, documents: list) -> str:
        """
        Format retrieved documents into context string.

        :param documents: list of documents
        :return: Mardown formatted text for RAG context
        """
        return "\n---\n".join(
            [
                f"# {' > '.join(result.parent_titles + [result.title])}\n{result.content}"
                for result in documents
                if result.include_in_answer
            ]
        )[: settings.RAG_CONTEXT_MAX_LENGTH]

    async def get_no_answer_response(
            self,
            session: aiohttp.ClientSession,
            language_service: LanguageService,
            documents: list
        ) -> RagResponse:
        """
        Generate response that no answer has been found
        """
        answer = Messages.NO_ANSWER + (
                Messages.RELEVANT_PAGES if any(document.include_in_answer for document in documents) else ""
        )
        return RagResponse(
                documents,
                self.rag_request,
                await language_service.translate_message(
                    "en", self.language, answer, session=session
                ),
                response_type=ResponseType.NO_CONTENT,
            )

    def format_rag_prompt(self, documents: list) -> str:
        """
        Generate RAG prompt including context
        """
        return Prompts.RAG.format(
            settings.INTEGREAT_REGIONS[self.region]["name"],
            self.language,
            self.rag_request.search_term,
            self.format_context(documents)
        )

    async def answer_valid(
        self,
        session: aiohttp.ClientSession,
        answer: str,
        documents: list[Document],
    ) -> bool:
        """
        Check if a given answer is valid
        """
        if not settings.RAG_FACT_CHECK:
            return True
        check = await self.llm_api.simple_prompt(
            session,
            Prompts.FACT_CHECK.format(answer, self.format_context(documents)),
        )
        if check.lower().startswith('not valid'):
            LOGGER.info(
                "Answer not valid. Question: %s\nAnswer: %s\nReason: %s",
                self.rag_request.search_term,
                answer,
                check
            )
        return answer != "" and check.lower().startswith("valid")

    async def extract_answer(self) -> RagResponse:
        """
        Search for pages that are related to the question and create
        answer that summarizes the content of found pages.

        return: a dict containing a response and sources
        """
        language_service = LanguageService()

        async with aiohttp.ClientSession() as session:
            if response := await self.skip_rag_answer(session, language_service):
                return response
            documents = await self.get_documents(session)
            rag_documents = (
                [document for document in documents if document.include_in_answer]
                [:settings.RAG_MAX_PAGES]
            )
            if not rag_documents:
                LOGGER.info("No documents found for : %s", self.rag_request.search_term)
                return await self.get_no_answer_response(session, language_service, documents)
            retries = 0
            while True:
                retries += 1
                answer = await self.llm_api.simple_prompt(
                    session, self.format_rag_prompt(rag_documents)
                )
                if await self.answer_valid(session, answer, rag_documents):
                    LOGGER.info(
                        "Finished generating answer. Question: %s\nAnswer: %s",
                        self.rag_request.search_term,
                        answer
                    )
                    break
                if retries >= 3:
                    LOGGER.info(
                        "Stopped after 3rd attempt. Could not generate valid answer for question: %s\n",
                        self.rag_request.search_term
                    )
                    answer = ""
                    break

            if answer == "":
                return await self.get_no_answer_response(session, language_service, documents)
            if self.shallow_search:
                answer = await language_service.translate_message(
                    "en",
                    self.language,
                    Messages.SHALLOW_SEARCH.format(self.rag_request.search_term),
                    True,
                    session=session,
                ) + answer
            return RagResponse(documents, self.rag_request, answer)

    async def check_documents_relevance(
        self,
        session: aiohttp.ClientSession,
        question: str,
        search_results: list,
    ) -> list:
        """
        Check if the retrieved documents are relevant for answering the question

        param question: a message/question from a user
        param content: a page content that could be relevant for answering the question
        return: list of documents with include_in_answer set
        """
        tasks = []
        for document in search_results:
            tasks.append(
                asyncio.create_task(self.llm_api.chat_prompt(
                    session,
                    LlmPrompt(settings.RAG_RELEVANCE_CHECK_MODEL, [
                        LlmMessage(Prompts.CHECK_DOCUMENT.format(
                            f"## {document.parent_titles}\n\n{document.content}"
                        ), "system"),
                        LlmMessage(question)]
                    )
                )
            ))
        llmresponses = await asyncio.gather(*tasks)
        for i, response in enumerate(llmresponses):
            llm_response = LlmResponse(response)
            LOGGER.info(
                "Using %s: %s",
                search_results[i].gui_source_path,
                str(llm_response)
            )
            search_results[i].include_in_answer = str(llm_response).lower().startswith("yes")
            search_results[i].reason_inclusion = str(llm_response)
        return search_results
