"""
RAG response
"""

from enum import StrEnum

import aiohttp

from integreat_chat.search.utils.search_response import Document

from .rag_request import RagRequest


class ResponseType(StrEnum):
    """
    Kind of response, exposed to clients via the wrapping div's ``title`` attribute
    (Zammad's HTML sanitizer strips other attributes and unknown class names)
    """

    ANSWER = "answer"
    NO_CONTENT = "no-content"
    NO_QUESTION = "no-question"
    HUMAN = "human"


class RagResponse:
    """
    Representation of RAG response
    """

    def __init__(
        self,
        documents: list[Document],
        request: RagRequest,
        rag_response: str,
        automatic_answers: bool = True,
        response_type: ResponseType = ResponseType.ANSWER,
    ):
        self.documents = documents
        self.request = request
        self.rag_response = rag_response
        self.automatic_answers = automatic_answers
        self.response_type = response_type

    async def render(self, session: aiohttp.ClientSession | None = None) -> str:
        """
        Render the response in the GUI language, translating from the answer
        language if necessary, and append the citation list.
        """
        if self.request.gui_language != self.request.last_message.use_language:
            message = await self.request.language_service.translate_message(
                self.request.last_message.use_language,
                self.request.gui_language,
                self.rag_response,
                True,
                session=session,
            )
        else:
            message = self.rag_response.replace("**", "")
        return (
            f'<div title="{self.response_type}">'
            f"{message}{self.create_citation()}</div>"
        )

    def create_citation(self):
        """
        Create human readable list of citations
        """
        sources = []
        for document in self.documents:
            if not document.include_in_answer:
                continue
            if self.request.gui_language != self.request.last_message.use_language:
                sources.append(
                    document.get_source_for_language(self.request.gui_language)
                )
            else:
                sources.append((document.chunk_source_path, document.title))

        citation = "".join(
            [
                f"<li><a href='{path}'>{title}</a></li>"
                for path, title in sources
                if title is not None
            ]
        )
        return f"\n<ul>{citation}</ul>" if citation else ""

    async def as_dict(self, session: aiohttp.ClientSession | None = None):
        """
        Response suitable for returning as JSON
        """
        translated_answer = await self.render(session=session)
        return {
            "answer": translated_answer,
            "original_answer": self.rag_response,
            "length_generated_answer": len(self.rag_response.split(" ")) + 1,
            "length_final_message": len(translated_answer.split(" ")) + 1,
            "status": "success",
            "messages": [message.as_dict() for message in self.request.messages],
            "rag_message": self.request.search_term,
            "rag_language": self.request.first_message.use_language,
            "automatic_answers": self.automatic_answers,
            "response_type": str(self.response_type),
            "details": [
                {
                    "source": document.chunk_source_path,
                    "score": document.score,
                    "included_in_answer": document.include_in_answer,
                    "reason_inclusion": document.reason_inclusion,
                    "context": document.content,
                }
                for document in self.documents
            ],
        }
