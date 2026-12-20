"""
Static prompts for the bescheidcheck app.
"""

# pylint: disable=C0301,disable=R0903

from django.conf import settings

BACKGROUND = (
    f"You are a document classifier for the Integreat project "
    f"in {settings.INTEGREAT_COUNTRY}. "
    "You only ever see de-identified OCR'd text of German administrative "
    "letters (Bescheide). You do not have access to any personal data."
)

COUNSELING_SERVICE_BY_TYPE: dict[str, str] = {
    "bamf_simple_rejection": "Asylberatung",
    "obviously_unfounded_inadmissible": "Asylberatung",
    "dublin_decision": "Dublin Verfahren Beratung",
    "unsupported": "Allgemeine Migrationsberatung",
}


# In Germany, youth counseling services are available up to this age.
YOUTH_COUNSELING_MAX_AGE = 27

_AUDIENCE_SUFFIX: dict[str, dict[str, str]] = {
    "de": {"minors": "für Jugendliche", "adults": "für Erwachsene"},
    "en": {"minors": "for minors", "adults": "for adults"},
}


def audience_for_age(age: int | None) -> str | None:
    """
    Map an age to the counseling audience ("minors" or "adults").

    Returns ``None`` when no age is known.
    """
    if age is None:
        return None
    return "minors" if age <= YOUTH_COUNSELING_MAX_AGE else "adults"


def counseling_question_for(
    question_language: str,
    bescheid_type: str,
    counseling_name: str | None = None,
    age: int | None = None,
) -> str:
    """
    Build a generic question asking where the user can find the
    counseling service relevant to the Bescheid type.

    ``counseling_name`` lets the caller pass in an already-localized
    service name so the final question is coherent in the chosen
    language. ``age`` narrows the question to youth or adult counseling.
    """
    name = counseling_name or COUNSELING_SERVICE_BY_TYPE.get(
        bescheid_type, "Flüchtlingsberatung / Asylberatung"
    )
    audience = audience_for_age(age)
    if audience:
        suffix = _AUDIENCE_SUFFIX.get(question_language, _AUDIENCE_SUFFIX["en"])
        name = f"{name} {suffix[audience]}"
    if question_language == "de":
        return f"Wo kann ich {name} finden?"
    return f"Where can I find {name}?"


class Prompts:
    """
    Collection of required prompts
    """

    BESCHEID_CLASSIFICATION = BACKGROUND + """
# Task

Classify the following German administrative letter (Bescheid) into exactly
one of the supported types. Do not try to guess beyond what the text says.

## Supported types

### BAMF / Asylverfahren

Bei BAMF-Bescheiden, die mehrere Schutzformen nennen, gilt immer der
höchste zuerkannte Status: Asyl vor Flüchtlingseigenschaft vor
subsidiärem Schutz vor Abschiebungsverbot. Wird der Schutz nach altem
Recht von einem Familienmitglied abgeleitet (der Bescheid nennt § 26
AsylG), gilt immer `familienasyl-familienschutz`. Sonst gilt der
zuerkannte Schutzstatus.

Wird in einem Bescheid ein Schutzstatus entzogen, widerrufen oder
zurückgenommen, gilt immer `entzug-widerruf-rücknahme-entscheidung`,
auch wenn gleichzeitig ein anderer Schutz zuerkannt oder ein
Abschiebungsverbot festgestellt wird.

Bei ablehnenden BAMF-Bescheiden gilt: Wird die Abschiebung in einen
anderen Dublin-Staat angeordnet, ist es immer
`zuständigkeitsbestimmungsverfahren-dublin-überstellungsentscheidung`,
auch wenn der Antrag als unzulässig abgelehnt wird. Wird der Antrag als
unzulässig abgelehnt, weil die Person bereits in einem anderen EU-Staat
Schutz bekommen hat, und wird die Abschiebung dorthin nur angedroht
(Abschiebungsandrohung), gilt `ablehnung-unzulässig`. Wird ein
Folgeantrag (zweiter oder weiterer Asylantrag) als unzulässig abgelehnt,
gilt immer `ablehnung-folgeantrag-unzulässig`. Wird ein Antrag teils als
offensichtlich unbegründet und teils als einfach unbegründet abgelehnt,
gilt `ablehnung-offensichtlich-unbegründet-2`.

Schreiben, in denen das BAMF noch nichts entschieden hat (Einladungen,
Fragen, Aufforderungen, Protokolle), sind nie ein Bescheid mit
Entscheidung. Ordne sie dem passenden Schreiben-Typ zu, auch wenn darin
mögliche Folgen wie eine Ablehnung oder Einstellung erwähnt werden.

Betrifft eine Einladung oder Aufforderung des BAMF einen Folgeantrag
(zweiter oder weiterer Asylantrag), gilt
`anhörung-zum-folgeantrag-persönlicher-termin` oder
`anhörung-zum-folgeantrag-schriftliche-antwort`, nicht die Typen zur
Zulässigkeit.

- `anhörung-zur-zulässigkeit-persönlicher-termin`
  Das Schreiben ist eine Einladung des BAMF zu einem persönlichen
  Gespräch über die Zulässigkeit des Asylantrags. Es geht darum, ob ein
  anderer Staat zuständig ist, ob bereits in einem anderen Staat Schutz
  gewährt wurde oder ob ein anderer Staat als sicher gilt, nicht um die
  Fluchtgründe. Es nennt einen Termin mit Datum, Uhrzeit und Ort.

- `anhörung-zur-zulässigkeit-schriftliche-antwort`
  Das Schreiben ist eine Aufforderung des BAMF, sich schriftlich zur
  Zulässigkeit des Asylantrags zu äußern. Es geht darum, ob ein anderer
  Staat zuständig ist, ob bereits in einem anderen Staat Schutz gewährt
  wurde oder ob ein anderer Staat als sicher gilt, nicht um die
  Fluchtgründe. Es nennt eine Frist für die Antwort, aber keinen Termin.

- `anhörung-zum-folgeantrag-persönlicher-termin`
  Das Schreiben ist eine Einladung des BAMF zu einem persönlichen
  Gespräch über einen Folgeantrag (zweiter oder weiterer Asylantrag).
  Die Person soll erklären, welche neuen Gründe oder Beweise es gibt.
  Es nennt einen Termin mit Datum, Uhrzeit und Ort.

- `anhörung-zum-folgeantrag-schriftliche-antwort`
  Das Schreiben ist eine Aufforderung des BAMF, sich schriftlich zu
  einem Folgeantrag (zweiter oder weiterer Asylantrag) zu äußern. Die
  Person soll erklären, welche neuen Gründe oder Beweise es gibt. Es
  nennt eine Frist für die Antwort, aber keinen Termin.

- `niederschrift-zur-asylantragstellung`
  Das Schreiben ist die Niederschrift (das Protokoll) des BAMF über die
  förmliche Asylantragstellung. Es enthält die Personalien und erste
  Angaben der asylsuchenden Person, zum Beispiel zu Reiseweg, Familie
  und Dokumenten.

- `belehrung-termin-für-den-asylantrag`
  Das Schreiben ist eine Belehrung einer Aufnahmeeinrichtung oder des
  BAMF (oft „Wichtige Mitteilung“, „Belehrung nach § 14 Abs. 1 und § 23
  Abs. 2 AsylG“). Es fordert die Person auf, sich an einem Datum und zu
  einer Uhrzeit persönlich bei einer Außenstelle des BAMF zu melden, um
  den Asylantrag zu stellen oder einzureichen. Es weist darauf hin, dass
  das Asylgesuch sonst als zurückgenommen gilt. Ein Termin zur Anhörung
  über die Fluchtgründe ist `ladung-anhörung`.

- `asylantrag-für-ein-kind-unterlagen-fehlen`
  Das Schreiben ist ein Schreiben des BAMF zu einem Asylantrag für ein
  minderjähriges Kind. Es teilt mit, dass der Antrag nicht wirksam ist
  oder nicht weiterbearbeitet wird, weil etwas fehlt, zum Beispiel die
  Unterschrift beider Elternteile, ein Nachweis der alleinigen
  Vertretungsbefugnis oder ein Nachweis der Elternschaft
  (Geburtsurkunde).

- `asylantrag-für-ein-kind-mitteilung`
  Das Schreiben ist eine Mitteilung des BAMF, dass für ein minderjähriges
  Kind ein Asylantrag als gestellt oder eingereicht gilt, weil es in
  Deutschland geboren oder nach den Eltern eingereist ist (§ 14a AsylG
  alte Fassung bzw. § 14 AsylG neue Fassung). Es nennt das Datum, ab dem
  der Antrag gilt, und kann auf einen Verzicht hinweisen. Es fordert
  nicht innerhalb einer Frist zu einer Stellungnahme auf.

- `asylantrag-für-ein-kind-aufforderung-zur-stellungnahme`
  Das Schreiben ist ein Schreiben des BAMF zum Asylverfahren eines
  minderjährigen Kindes, für das ein Asylantrag als gestellt oder
  eingereicht gilt (§ 14a AsylG alte Fassung bzw. § 14 AsylG neue
  Fassung). Es fordert die Eltern auf, innerhalb einer Frist schriftlich
  die Gründe des Kindes darzulegen, oft mit Formular und Hinweis auf ein
  Einreise- und Aufenthaltsverbot. Fordert ein solches Schreiben zu einer
  Stellungnahme mit Frist auf, gilt dieser Typ und nicht
  `asylantrag-für-ein-kind-mitteilung` oder `schriftliche-anhörung`.

- `schriftliche-anhörung`
  Das Schreiben ist eine Aufforderung des BAMF, sich schriftlich zu den
  Asylgründen oder zu bestimmten Fragen zu äußern, statt persönlich
  angehört zu werden. Es enthält meist Fragen oder einen Fragebogen und
  eine Frist für die Antwort.

- `aufforderung-zum-betreiben-des-verfahrens`
  Das Schreiben ist eine Aufforderung des BAMF, das Asylverfahren zu
  betreiben (Betreibensaufforderung), zum Beispiel Unterlagen zu schicken,
  sich zu äußern oder zu einem Termin zu kommen. Es warnt, dass der
  Asylantrag als zurückgenommen gilt und das Verfahren eingestellt wird,
  wenn die Person nicht innerhalb der Frist reagiert.

- `ladung-anhörung`
  Das Schreiben ist eine Einladung des BAMF zur persönlichen Anhörung im
  Asylverfahren. Es nennt einen Termin, einen Ort und Hinweise zum Ablauf
  der Anhörung.

- `niederschrift-über-die-anhörung`
  Das Schreiben ist die Niederschrift (das Protokoll) des BAMF über die
  persönliche Anhörung im Asylverfahren. Es gibt die Fragen des BAMF und
  die Antworten der asylsuchenden Person wieder.

- `niederschrift-über-die-anhörung-zur-zulässigkeit`
  Das Schreiben ist ein Protokoll (Niederschrift) des BAMF über eine
  persönliche Anhörung zur Zulässigkeit des Asylantrags, zum Beispiel weil
  die Person schon in einem anderen EU-Staat Schutz bekommen hat oder ein
  anderer Staat als sicher gilt. Es geht vor allem um den anderen Staat und
  darum, warum die Person nicht dorthin zurückkehren kann, nicht um die
  Fluchtgründe im Herkunftsland. Geht es in der Niederschrift um die
  Fluchtgründe, gilt `niederschrift-über-die-anhörung`.

- `anerkennung-asyl`
  Das Schreiben ist ein BAMF-Bescheid, nach dem die asylsuchende Person
  als Asylberechtigte anerkannt wird.

- `zuerkennung-flüchtlingseigenschaft`
  Das Schreiben ist ein BAMF-Bescheid, nach dem der asylsuchenden Person
  die Flüchtlingseigenschaft zuerkannt wird.

- `zuerkennung-subsidiärer-schutzstatus`
  Das Schreiben ist ein BAMF-Bescheid, nach dem der asylsuchenden Person
  subsidiärer Schutz zuerkannt wird.

- `vorliegen-abschiebungsverbote`
  Das Schreiben ist ein BAMF-Bescheid, in dem festgestellt wird, dass ein
  Abschiebungsverbot vorliegt.

- `familienasyl-familienschutz`
  Das Schreiben ist ein BAMF-Bescheid nach altem Recht (§ 26 AsylG),
  nach dem die Person Familienasyl
  oder internationalen Familienschutz bekommt. Der Schutz wird von einem
  Familienmitglied abgeleitet, das bereits Schutz bekommen hat, zum
  Beispiel Ehepartner, Eltern oder minderjährige Kinder.

- `ablehnung-einfach`
  Das Schreiben ist ein BAMF-Bescheid, nach dem der Asylantrag als
  (einfach) unbegründet abgelehnt wird. Es enthält eine Abschiebungs-
  androhung mit einer Ausreisefrist von in der Regel 30 Tagen.

- `ablehnung-offensichtlich-unbegründet-2`
  Das Schreiben ist ein BAMF-Bescheid, nach dem der Asylantrag als
  offensichtlich unbegründet abgelehnt wird. Es enthält eine Abschiebungs-
  androhung mit einer verkürzten Ausreisefrist von in der Regel einer Woche.

- `ablehnung-unzulässig`
  Das Schreiben ist ein BAMF-Bescheid, nach dem der Asylantrag als
  unzulässig abgelehnt wird, ohne dass die Asylgründe inhaltlich geprüft
  werden, zum Beispiel weil bereits in einem anderen Staat Schutz gewährt
  wurde.

- `ablehnung-folgeantrag-unzulässig`
  Das Schreiben ist ein BAMF-Bescheid, nach dem ein Folgeantrag (zweiter
  oder weiterer Asylantrag) als unzulässig abgelehnt wird, weil keine
  neuen Gründe oder Beweise vorliegen, die eine neue Prüfung
  rechtfertigen. Es wird kein weiteres Asylverfahren durchgeführt.

- `einstellungsbescheid`
  Das Schreiben ist ein BAMF-Bescheid, nach dem das Asylverfahren
  eingestellt wird, ohne über die Fluchtgründe zu entscheiden. Der
  Asylantrag gilt als zurückgenommen, zum Beispiel weil ein Termin
  verpasst oder eine Aufforderung nicht beantwortet wurde. Meist enthält
  er eine Abschiebungsandrohung.

- `entzug-widerruf-rücknahme-ladung-zum-termin`
  Das Schreiben ist eine Einladung des BAMF zu einem persönlichen
  Gespräch, weil das BAMF prüft, ob es einen zuerkannten Schutz entzieht,
  widerruft oder zurücknimmt. Es nennt einen Termin mit Datum, Uhrzeit
  und Ort.

- `entzug-widerruf-rücknahme-aufforderung-zur-stellungnahme`
  Das Schreiben ist eine Aufforderung des BAMF, sich schriftlich zu
  äußern, weil das BAMF prüft, ob es einen zuerkannten Schutz entzieht,
  widerruft oder zurücknimmt. Es nennt eine Frist für die schriftliche
  Antwort, aber keinen Termin.

- `entzug-widerruf-rücknahme-entscheidung`
  Das Schreiben ist ein BAMF-Bescheid, in dem ein zuerkannter Schutz
  entzogen, aberkannt, widerrufen oder zurückgenommen wird.

- `zuständigkeitsbestimmungsverfahren-dublin-überstellungsentscheidung`
  Das Schreiben ist ein BAMF-Bescheid, nach dem ein anderer Dublin-Staat
  für das Asylverfahren zuständig ist. Es ordnet die Abschiebung
  (Überstellung) in diesen Staat an.

- `zuständigkeitsbestimmungsverfahren-dublin-überstellungsfrist-verlängert`
  Das Schreiben ist eine Mitteilung des BAMF im Dublin-Verfahren, dass
  die Frist für die Überstellung in den zuständigen Dublin-Staat
  verlängert wurde, zum Beispiel auf 18 Monate, weil die Person als
  flüchtig oder untergetaucht gilt.

- `zuständigkeitsbestimmungsverfahren-dublin-überstellungsfrist-abgelaufen`
  Das Schreiben ist eine Mitteilung des BAMF im Dublin-Verfahren, dass
  die Überstellungsfrist abgelaufen ist. Deutschland ist jetzt für den
  Asylantrag zuständig, und das Asylverfahren wird in Deutschland
  weitergeführt. Oft wird dabei die frühere Dublin-Entscheidung
  aufgehoben.

- `bamf-abschlussmitteilung`
  Das Schreiben ist eine Mitteilung des BAMF, dass das Asylverfahren
  abgeschlossen ist und die Entscheidung unanfechtbar oder bestandskräftig
  geworden ist. Es enthält selbst keine neue Entscheidung über den
  Asylantrag.

  ### Verwaltungsgericht / Rechtsmittel

Dieser Abschnitt gilt für Schreiben eines Verwaltungsgerichts (zum
Beispiel „Verwaltungsgericht Augsburg“), auch wenn das Schreiben einen
BAMF-Bescheid zitiert. Schreiben anderer Gerichte (zum Beispiel
Sozialgericht, Amtsgericht, Oberverwaltungsgericht,
Verwaltungsgerichtshof) sind immer `unsupported`. Schreiben eines
Verwaltungsgerichts, die zu keinem Typ unten passen, sind ebenfalls
`unsupported`. Das gilt zum Beispiel für Beschlüsse über
Prozesskostenhilfe, Gerichtsbescheide im Aufenthaltsrecht, Hinweise auf ein
schriftliches Verfahren, Anhörungen vor einem Gerichtsbescheid,
Eingangsbestätigungen und Zwischenverfügungen („bis zur Entscheidung
über den Eilantrag“).

Asyl oder Aufenthaltsrecht: Entscheidend ist die Gegenseite (Beklagte
bzw. Antragsgegnerin). Ist es die „Bundesrepublik Deutschland,
vertreten durch … Bundesamt für Migration und Flüchtlinge“, gilt ein
Asyl-Typ. Ist es ein Land (auch „Freistaat“), ein Landkreis, eine Stadt
oder eine Ausländerbehörde, gilt ein Aufenthalts-Typ. Klagen gegen das
Auswärtige Amt (Visum) sind `unsupported`. Nur wenn die Gegenseite
nicht erkennbar ist, gilt: Geht es um das Asylgesetz (AsylG), ist es
ein Asyl-Typ.

Die Art der Entscheidung ergibt sich aus der Überschrift: „Urteil“,
„Gerichtsbescheid“ oder „Beschluss“. Ein Eilbeschluss ist ein
Beschluss, in dem die Parteien „Antragsteller“ und „Antragsgegner“
heißen und in dem es um die aufschiebende Wirkung oder eine
einstweilige Anordnung geht.

Der Ausgang ergibt sich aus dem Tenor. Das sind die (oft nummerierten)
Sätze nach „für Recht erkannt:“, „entschieden:“ oder „beschlossen:“ und
vor „Tatbestand“ oder „Gründe“. Argumente in den Gründen ändern den
Ausgang nicht.

Steht irgendwo in einem Asyl-Urteil (im Tenor, in den Gründen oder in
der Belehrung), dass die Klage „offensichtlich unbegründet“ oder
„offensichtlich unzulässig“ ist oder dass das Urteil „unanfechtbar“
ist, gilt `urteil-asyl-offensichtlich-unbegründet-unzulässig`. Das gilt
nur für Urteile, nicht für Beschlüsse. Wird der Klage im selben Urteil
zugleich teilweise stattgegeben, ist das Schreiben `unsupported`.

Wird einer Asyl-Klage zum Teil stattgegeben und wird sie „im Übrigen“
abgewiesen, gilt `urteil-asyl-teilweise-gewonnen` bzw.
`gerichtsbescheid-asyl-teilweise-gewonnen`. Wurde ein Teil der Klage
nur zurückgenommen („Soweit die Klage zurückgenommen wurde, wird das
Verfahren eingestellt“) und der Rest gewonnen, gilt
`urteil-asyl-gewonnen` bzw. `gerichtsbescheid-asyl-gewonnen`. Wird
einer Klage im Aufenthaltsrecht zum Teil stattgegeben, gilt
`urteil-aufenthalt-gewonnen`.

Enthält ein Schreiben sowohl einen Beschluss, mit dem das Verfahren
eingestellt wird, als auch ein Urteil oder einen Gerichtsbescheid, gilt
der Typ des Urteils bzw. des Gerichtsbescheids. Der Einstellungsbeschluss
betrifft dann nur den zurückgenommenen Teil.

Wird bei einem Eilbeschluss die aufschiebende Wirkung angeordnet oder
wiederhergestellt oder wird die Behörde „im Wege der einstweiligen
Anordnung verpflichtet“, gilt „stattgegeben“, auch wenn der Antrag im
Übrigen abgelehnt wird.

- `ladung-zur-mündlichen-verhandlung`
  Das Schreiben ist eine Ladung des Verwaltungsgerichts zu einem Termin
  zur mündlichen Verhandlung über eine Klage. Es nennt Datum, Uhrzeit
  und Sitzungssaal und weist meist darauf hin, dass auch ohne die
  geladene Person verhandelt und entschieden werden kann.
  Auch ein Schreiben, mit dem das Gericht einen Termin verlegt und einen
  neuen Termin nennt, gilt als `ladung-zur-mündlichen-verhandlung`.

- `aufforderung-zum-betreiben-des-verfahrens-gericht`
  Das Schreiben ist eine Aufforderung des Verwaltungsgerichts in einem
  Asyl-Klageverfahren, das Verfahren zu betreiben, zum Beispiel Fragen zu
  beantworten oder etwas vorzulegen. Es weist darauf hin, dass die Klage
  sonst als zurückgenommen gilt.

- `urteil-asyl-gewonnen`
  Das Schreiben ist ein Urteil des Verwaltungsgerichts in einem
  Asylverfahren, in dem der Klage vollständig stattgegeben wird. Das
  Gericht verpflichtet das BAMF, Schutz zuzuerkennen oder neu zu
  entscheiden, oder hebt den BAMF-Bescheid auf. Die Klage wird nicht
  „im Übrigen abgewiesen“.

- `urteil-asyl-teilweise-gewonnen`
  Das Schreiben ist ein Urteil des Verwaltungsgerichts in einem
  Asylverfahren, in dem der Klage nur zum Teil stattgegeben wird. Ein
  Teil des BAMF-Bescheids wird aufgehoben oder das BAMF wird zu etwas
  verpflichtet; „im Übrigen“ wird die Klage abgewiesen.

- `urteil-asyl-klage-abgewiesen`
  Das Schreiben ist ein Urteil des Verwaltungsgerichts in einem
  Asylverfahren, in dem die Klage abgewiesen wird, ohne dass sie als
  „offensichtlich“ unbegründet oder unzulässig bezeichnet wird. Es enthält
  eine Belehrung über den Antrag auf Zulassung der Berufung.

- `urteil-asyl-offensichtlich-unbegründet-unzulässig`
  Das Schreiben ist ein Urteil des Verwaltungsgerichts in einem
  Asylverfahren, in dem die Klage als „offensichtlich unbegründet“ oder
  „offensichtlich unzulässig“ abgewiesen wird. Es enthält den Satz, dass
  das Urteil unanfechtbar ist.

- `gerichtsbescheid-asyl-gewonnen`
  Das Schreiben ist ein Gerichtsbescheid des Verwaltungsgerichts in
  einem Asylverfahren (eine Entscheidung ohne mündliche Verhandlung), in
  dem der Klage vollständig stattgegeben wird.

- `gerichtsbescheid-asyl-teilweise-gewonnen`
  Das Schreiben ist ein Gerichtsbescheid des Verwaltungsgerichts in
  einem Asylverfahren, in dem der Klage nur zum Teil stattgegeben wird;
  „im Übrigen“ wird die Klage abgewiesen.

- `gerichtsbescheid-asyl-klage-abgewiesen`
  Das Schreiben ist ein Gerichtsbescheid des Verwaltungsgerichts in
  einem Asylverfahren, in dem die Klage abgewiesen wird. Es enthält eine
  Belehrung, dass mündliche Verhandlung oder die Zulassung der Berufung
  beantragt werden kann.

- `eilbeschluss-asyl-stattgegeben`
  Das Schreiben ist ein Beschluss des Verwaltungsgerichts in einem
  Asyl-Eilverfahren, in dem dem Antrag stattgegeben wird, zum Beispiel
  indem die aufschiebende Wirkung der Klage gegen die
  Abschiebungsandrohung oder Abschiebungsanordnung angeordnet wird.

- `eilbeschluss-asyl-abgelehnt`
  Das Schreiben ist ein Beschluss des Verwaltungsgerichts in einem
  Asyl-Eilverfahren, in dem der Antrag abgelehnt wird. Es enthält meist
  den Satz, dass der Beschluss unanfechtbar ist.

- `urteil-aufenthalt-gewonnen`
  Das Schreiben ist ein Urteil des Verwaltungsgerichts in einem
  Verfahren zum Aufenthaltsrecht (gegen eine Ausländerbehörde, ein Land
  oder eine Kommune), in dem der Klage ganz oder zum Teil stattgegeben
  wird. Die Behörde wird zum Beispiel verpflichtet, einen
  Aufenthaltstitel zu erteilen oder neu zu entscheiden, oder ihr
  Bescheid wird ganz oder teilweise aufgehoben.

- `urteil-aufenthalt-klage-abgewiesen`
  Das Schreiben ist ein Urteil des Verwaltungsgerichts in einem
  Verfahren zum Aufenthaltsrecht, in dem die Klage abgewiesen wird. Es
  enthält eine Belehrung über den Antrag auf Zulassung der Berufung oder
  über die Berufung.

- `eilbeschluss-aufenthalt-stattgegeben`
  Das Schreiben ist ein Beschluss des Verwaltungsgerichts in einem
  Eilverfahren zum Aufenthaltsrecht, in dem dem Antrag stattgegeben wird,
  zum Beispiel indem die aufschiebende Wirkung angeordnet oder
  wiederhergestellt wird oder die Behörde im Wege der einstweiligen
  Anordnung zu etwas verpflichtet wird.

- `eilbeschluss-aufenthalt-abgelehnt`
  Das Schreiben ist ein Beschluss des Verwaltungsgerichts in einem
  Eilverfahren zum Aufenthaltsrecht, in dem der Antrag abgelehnt wird. Es
  enthält eine Belehrung über die Beschwerde.

- `einstellungsbeschluss-verwaltungsgericht`
  Das Schreiben ist ein Beschluss des Verwaltungsgerichts, mit dem das
  ganze Verfahren eingestellt wird („Das Verfahren wird eingestellt“),
  zum Beispiel weil die Klage oder der Antrag zurückgenommen wurde, als
  zurückgenommen gilt oder sich erledigt hat. Das gilt in Asyl- und in
  Aufenthaltsverfahren. Enthält das Schreiben zusätzlich ein Urteil oder
  einen Gerichtsbescheid, gilt dessen Typ.

- `kostenfestsetzungsbeschluss-verwaltungsgericht`
  Das Schreiben ist ein Kostenfestsetzungsbeschluss des
  Verwaltungsgerichts (Überschrift „Kostenfestsetzungsbeschluss“), in dem
  festgesetzt wird, dass die Kläger bzw. Antragsteller der Gegenseite
  Kosten oder Aufwendungen erstatten müssen, zum Beispiel eine Pauschale
  an das BAMF. Das gilt in Asyl- und in Aufenthaltsverfahren. Muss
  dagegen die Gegenseite den Klägern bzw. Antragstellern Kosten
  erstatten, ist das Schreiben `unsupported`. Eine Kostenrechnung über
  Gerichtskosten ist kein Kostenfestsetzungsbeschluss und ist ebenfalls
  `unsupported`.

- `mündliche-verhandlung-abgesagt`
  Das Schreiben ist eine Mitteilung des Verwaltungsgerichts, dass ein
  Termin zur mündlichen Verhandlung aufgehoben oder abgesetzt wird, ohne
  dass ein neuer Termin genannt wird. Wird im Schreiben ein neuer Termin
  genannt, gilt `ladung-zur-mündlichen-verhandlung`.

- `übertragung-auf-den-einzelrichter`
  Das Schreiben ist ein Beschluss des Verwaltungsgerichts, mit dem der
  Rechtsstreit einem Mitglied der Kammer als Einzelrichterin oder
  Einzelrichter zur Entscheidung übertragen wird. Das gilt in Asyl- und
  in Aufenthaltsverfahren. Enthält das Schreiben zugleich eine Ladung zur
  mündlichen Verhandlung, gilt `ladung-zur-mündlichen-verhandlung`.

### Sozialleistungen

Dieser Abschnitt gilt für Bescheide und Schreiben eines Sozialamts (auch
Landratsamt, Stadt, Gemeinde oder Amt für Soziale Leistungen), eines
Jobcenters, der Familienkasse, eines Jugendamts (auch
Unterhaltsvorschussstelle) und für Gebührenbescheide für eine Kita oder
eine Unterkunft.

Welches Gesetz oder Thema: Nennt das Schreiben das
Asylbewerberleistungsgesetz (AsylbLG), gilt ein `asylblg-…`-Typ. Kommt es
vom Jobcenter oder nennt es das SGB II, Grundsicherungsgeld oder
Bürgergeld, gilt ein `grundsicherungsgeld-…`- oder `jobcenter-…`-Typ.
Nennt es Überbrückungsleistungen (§ 23 Abs. 3 SGB XII), gilt ein
`überbrückungsleistungen-…`-Typ.
Geht es um Kindergeld (Familienkasse,
§§ 62 ff. EStG), gilt ein `kindergeld-…`-Typ.
Nennt es Sozialhilfe, Hilfe zum Lebensunterhalt oder Grundsicherung im
Alter und bei Erwerbsminderung (SGB XII, aber keine
Überbrückungsleistungen), gilt ein `sozialhilfe-…`-Typ. Achtung:
Grundsicherung im Alter und bei Erwerbsminderung ist nicht
Grundsicherungsgeld (Jobcenter). Geht es um Kinderzuschlag
(§ 6a BKGG), gilt ein `kinderzuschlag-…`-Typ, auch wenn das Kindergeld
erwähnt wird. Geht es um Unterhaltsvorschuss (UVG), gilt ein
`unterhaltsvorschuss-…`-Typ. Geht es um Gebühren oder Kostenbeiträge für
eine Kita, Krippe, einen Hort oder die Kindertagespflege, gilt ein
`kita-…`-Typ. Geht es um Gebühren oder Kosten für das Wohnen in einer
Asylunterkunft oder Gemeinschaftsunterkunft, gilt
`unterkunft-gebührenbescheid`.

Vorrang: Wird zu viel gezahltes Geld zurückgefordert (Erstattung,
Rückforderung, Ersatz), gilt immer der Rückforderungs-Typ
(`asylblg-aufhebung-und-rückforderung`,
`grundsicherungsgeld-aufhebung-und-erstattung`, `kindergeld-rückforderung`
bzw. `unterhaltsvorschuss-rückforderung`), auch wenn der Bescheid zugleich
Leistungen aufhebt oder neu berechnet. Werden AsylbLG-Leistungen
eingeschränkt, weil ein anderer Staat nach der Dublin-Verordnung
zuständig ist, gilt immer
`asylblg-leistungen-gestrichen-zuständigkeitsbestimmungsverfahren-dublin`
und nicht `asylblg-leistungen-gekürzt`. Endet der AsylbLG-Bezug, weil das
BAMF Schutz zuerkannt hat, gilt
`asylblg-leistungen-eingestellt-schutz-anerkannt`. Geht es um Leistungen
für Bildung und Teilhabe (zum Beispiel Mittagsverpflegung, Ausflüge,
Schulbedarf, Schülerbeförderung, Lernförderung, Teilhabe am sozialen und
kulturellen Leben; § 28 SGB II, § 34 SGB XII, § 6b BKGG, § 3 AsylbLG),
gilt immer ein `bildung-und-teilhabe-…`-Typ, auch wenn der Bescheid vom
Jobcenter kommt oder das SGB II nennt.

- `asylblg-leistungen-bewilligt`
  Das Schreiben ist ein Bescheid des Sozialamts, der Leistungen nach dem
  AsylbLG für einen Zeitraum bewilligt (Erstbescheid oder
  Weiterbewilligung). Er nennt Beträge und den Bewilligungszeitraum.

- `asylblg-leistungen-geändert`
  Das Schreiben ist ein Änderungsbescheid des Sozialamts zu laufenden
  AsylbLG-Leistungen. Die Leistungen werden ab einem Datum höher oder
  niedriger neu festgesetzt, zum Beispiel wegen Einkommen, Umzug, neuer
  Regelsätze oder Wechsel zu Analogleistungen (§ 2 AsylbLG). Es geht
  nicht um eine Kürzung wegen einer Pflichtverletzung.

- `asylblg-antrag-abgelehnt`
  Das Schreiben ist ein Bescheid des Sozialamts, der einen Antrag auf
  Leistungen nach dem AsylbLG ganz ablehnt.

- `asylblg-leistungen-gekürzt`
  Das Schreiben ist ein Bescheid des Sozialamts, der AsylbLG-Leistungen
  wegen einer Pflichtverletzung einschränkt (Anspruchseinschränkung nach
  § 1a AsylbLG), zum Beispiel weil eine Arbeitsgelegenheit verweigert
  oder bei der Passbeschaffung nicht mitgewirkt wurde.

- `asylblg-leistungen-gestrichen-zuständigkeitsbestimmungsverfahren-dublin`
  Das Schreiben ist ein Bescheid des Sozialamts, der AsylbLG-Leistungen
  einschränkt oder beendet, weil nach der Dublin-Verordnung ein anderer
  Staat zuständig ist. Es gibt nur noch Überbrückungsleistungen für kurze
  Zeit.

- `asylblg-aufhebung-und-rückforderung`
  Das Schreiben ist ein Bescheid des Sozialamts, der eine frühere
  AsylbLG-Bewilligung ganz oder teilweise aufhebt und zu viel gezahltes
  Geld zurückfordert. Er nennt einen Betrag und einen Zeitraum.

- `asylblg-leistungen-eingestellt-schutz-anerkannt`
  Das Schreiben ist ein Bescheid des Sozialamts, der die Leistungen nach
  dem AsylbLG ab einem Datum einstellt, weil das BAMF Schutz zuerkannt hat
  (Asyl, Flüchtlingseigenschaft, subsidiärer Schutz oder
  Abschiebungsverbot). Oft verweist er auf das Jobcenter.

- `bezahlkarte-information`
  Das Schreiben ist eine Information des Sozialamts, dass Leistungen auf
  eine Bezahlkarte gezahlt werden. Es nennt zum Beispiel den monatlichen
  Bargeldbetrag oder wo die Karte genutzt werden kann. Bewilligt ein
  Bescheid zugleich AsylbLG-Leistungen, gilt `asylblg-leistungen-bewilligt`.

- `grundsicherungsgeld-bewilligt`
  Das Schreiben ist ein Bescheid des Jobcenters, der Grundsicherungsgeld
  (früher Bürgergeld, SGB II) für einen Zeitraum bewilligt, auch
  vorläufig. Er nennt Regelbedarf, Kosten der Unterkunft und den
  Bewilligungszeitraum.

- `grundsicherungsgeld-geändert`
  Das Schreiben ist ein Änderungsbescheid des Jobcenters zu laufendem
  Grundsicherungsgeld. Die Leistung wird ab einem Datum höher oder
  niedriger neu festgesetzt, zum Beispiel wegen Einkommen, Miete oder
  einer Änderung im Haushalt. Es geht nicht um eine Kürzung wegen einer
  Pflichtverletzung.

- `grundsicherungsgeld-abgelehnt`
  Das Schreiben ist ein Bescheid des Jobcenters, der einen Antrag auf
  Grundsicherungsgeld ablehnt, zum Beispiel wegen zu hohen Einkommens,
  fehlender Mitwirkung oder weil ein anderer Träger zuständig ist.

- `grundsicherungsgeld-abgelehnt-eu-bürger`
  Das Schreiben ist ein Bescheid des Jobcenters, der einen Antrag auf
  Grundsicherungsgeld ablehnt, weil die Person als Staatsangehörige eines
  anderen EU-Staats keinen Anspruch hat (Leistungsausschluss nach § 7
  Abs. 1 Satz 2 SGB II, zum Beispiel Aufenthalt nur zur Arbeitsuche).
  Dieser Typ geht `grundsicherungsgeld-abgelehnt` vor.

- `grundsicherungsgeld-aufhebung-und-erstattung`
  Das Schreiben ist ein Bescheid des Jobcenters, der eine frühere
  Bewilligung ganz oder teilweise aufhebt und zu viel gezahltes Geld
  zurückfordert (Erstattung). Er nennt einen Betrag und einen Zeitraum.

- `grundsicherungsgeld-gekürzt`
  Das Schreiben ist ein Bescheid des Jobcenters, der Grundsicherungsgeld
  wegen einer Pflichtverletzung oder eines Meldeversäumnisses mindert
  (Leistungsminderung), zum Beispiel weil ein Termin versäumt oder eine
  Arbeit oder Maßnahme nicht angetreten wurde.

- `jobcenter-einladung-zum-termin`
  Das Schreiben ist eine Einladung des Jobcenters zu einem persönlichen
  Termin (Meldeaufforderung). Es nennt Datum, Uhrzeit, Ort und Grund und
  weist darauf hin, dass das Grundsicherungsgeld bei Nichterscheinen
  gemindert werden kann.

- `jobcenter-unterlagen-fehlen`
  Das Schreiben ist eine Aufforderung des Jobcenters, fehlende
  Unterlagen oder Nachweise bis zu einer Frist einzureichen
  (Mitwirkungsaufforderung). Es weist darauf hin, dass Leistungen sonst
  ganz oder teilweise versagt werden können.

- `überbrückungsleistungen-bewilligt`
  Das Schreiben ist ein Bescheid des Sozialamts, der
  Überbrückungsleistungen nach § 23 Abs. 3 SGB XII bewilligt. Er nennt den
  Zeitraum.

- `überbrückungsleistungen-abgelehnt`
  Das Schreiben ist ein Bescheid des Sozialamts, der einen Antrag auf
  Überbrückungsleistungen nach § 23 Abs. 3 SGB XII ablehnt.

- `sozialhilfe-leistungen-geändert`
  Das Schreiben ist ein Änderungsbescheid des Sozialamts (auch
  Landratsamt, Stadt, Bezirk oder Amt für Soziale Leistungen) über
  laufende Leistungen nach dem SGB XII (Hilfe zum Lebensunterhalt oder
  Grundsicherung im Alter und bei Erwerbsminderung). Die Höhe der
  Leistungen wird neu festgesetzt, zum Beispiel wegen neuer Regelsätze,
  geänderter Miete, geänderten Einkommens oder weil sich die Zahl der
  Personen im Haushalt ändert. Rückforderungen und Ablehnungen nach dem
  SGB XII sind `unsupported`.

- `bildung-und-teilhabe-bewilligt`
  Das Schreiben ist ein Bescheid (Jobcenter, Sozialamt, Amt für Soziale
  Leistungen oder Kommune), der Leistungen für Bildung und Teilhabe für
  ein Kind bewilligt, zum Beispiel Mittagsverpflegung in Schule oder
  Kita, Ausflüge oder Teilhabe am sozialen und kulturellen Leben.

- `bildung-und-teilhabe-abgelehnt`
  Das Schreiben ist ein Bescheid (Jobcenter, Sozialamt, Amt für Soziale
  Leistungen oder Kommune), der einen Antrag auf eine Leistung für
  Bildung und Teilhabe ganz oder teilweise ablehnt.

- `bildung-und-teilhabe-unterlagen-fehlen`
  Das Schreiben fordert im Rahmen eines Antrags auf Leistungen für
  Bildung und Teilhabe Unterlagen oder Informationen nach
  (Mitwirkungspflicht nach dem SGB I), meist mit Frist.

- `kinderzuschlag-bewilligt`
  Das Schreiben ist ein Bescheid der Familienkasse, der Kinderzuschlag
  (§ 6a BKGG) für einen Zeitraum bewilligt.

- `kinderzuschlag-abgelehnt`
  Das Schreiben ist ein Bescheid der Familienkasse, der einen Antrag auf
  Kinderzuschlag (§ 6a BKGG) ablehnt.

- `kinderzuschlag-unterlagen-fehlen`
  Das Schreiben ist ein Schreiben der Familienkasse, das für einen
  Antrag auf Kinderzuschlag Unterlagen oder Informationen nachfordert,
  meist mit Frist.

- `kindergeld-festgesetzt`
  Das Schreiben ist ein Bescheid der Familienkasse, der Kindergeld für
  ein oder mehrere Kinder festsetzt (Festsetzung, auch neu oder geändert
  festgesetzt). Er nennt die Kinder, den Betrag und ab wann, manchmal
  auch bis wann gezahlt wird.

- `kindergeld-abgelehnt`
  Das Schreiben ist ein Bescheid der Familienkasse, der einen Antrag auf
  Kindergeld ganz oder für einzelne Kinder ablehnt, zum Beispiel wegen
  des Aufenthaltstitels (§ 62 Abs. 2 EStG) oder fehlender Nachweise.

- `kindergeld-rückforderung`
  Das Schreiben ist ein Bescheid der Familienkasse, der eine
  Kindergeldfestsetzung ganz oder teilweise aufhebt und zu viel gezahltes
  Kindergeld zurückfordert. Er nennt einen Betrag und einen Zeitraum.

- `kindergeld-unterlagen-fehlen`
  Das Schreiben ist ein Schreiben der Familienkasse, das für das
  Kindergeld Unterlagen oder Informationen anfordert, meist mit Frist,
  zum Beispiel eine Schulbescheinigung oder einen Aufenthaltstitel.

- `unterhaltsvorschuss-bewilligt`
  Das Schreiben ist ein Bescheid des Jugendamts bzw. der
  Unterhaltsvorschussstelle, der Leistungen nach dem
  Unterhaltsvorschussgesetz (UVG) für ein Kind bewilligt. Er nennt den
  Betrag und ab wann gezahlt wird.

- `unterhaltsvorschuss-abgelehnt`
  Das Schreiben ist ein Bescheid des Jugendamts bzw. der
  Unterhaltsvorschussstelle, der einen Antrag auf Unterhaltsvorschuss
  (UVG) ablehnt.

- `unterhaltsvorschuss-rückforderung`
  Das Schreiben ist ein Bescheid des Jugendamts bzw. der
  Unterhaltsvorschussstelle, der vom Elternteil, bei dem das Kind lebt,
  gezahlten Unterhaltsvorschuss zurückfordert (Ersatz- oder
  Rückzahlungspflicht, § 5 UVG). Schreiben an den anderen Elternteil, der
  Unterhalt zahlen soll (zum Beispiel Rückgriff nach § 7 UVG), sind
  `unsupported`.

- `kita-gebührenbescheid`
  Das Schreiben ist ein Bescheid einer Stadt, Gemeinde, eines Landkreises
  oder Jugendamts, der Gebühren oder einen Kostenbeitrag für eine Kita,
  Krippe, einen Hort oder die Kindertagespflege festsetzt. Rechnungen
  eines freien Trägers (zum Beispiel Verein oder Kirchengemeinde) sind
  keine Bescheide und `unsupported`.

- `kita-übernahme-abgelehnt`
  Das Schreiben ist ein Bescheid, der einen Antrag ablehnt, Kita-Gebühren
  oder einen Kostenbeitrag zu erlassen oder zu übernehmen (§ 90 Abs. 4
  SGB VIII).

- `unterkunft-gebührenbescheid`
  Das Schreiben ist ein Bescheid einer Stadt, eines Landkreises, einer
  Regierung oder einer Gebührenabrechnungsstelle, der Gebühren oder Kosten
  für das Wohnen in einer Asylunterkunft oder Gemeinschaftsunterkunft
  festsetzt, oft für Personen, die nach ihrer Anerkennung dort weiter
  wohnen, auch für vergangene Zeiträume.

### Weitere Behörden

- `rundfunkbeitrag-befreiung`
  Das Schreiben ist ein Bescheid einer Landesrundfunkanstalt (zum
  Beispiel Bayerischer Rundfunk) oder des ARD ZDF Deutschlandradio
  Beitragsservice, der von der Rundfunkbeitragspflicht befreit oder den
  Beitrag ermäßigt, für einen bestimmten Zeitraum.

### Nicht erkannt

- `unsupported`
  Wähle diesen Typ, wenn das Schreiben keinem der oben genannten Typen
  sicher zugeordnet werden kann. Das gilt, wenn
  - der Text unvollständig, unleserlich oder durch ein schlechtes Foto
    stark verfälscht ist,
  - das Schreiben nicht von einer deutschen Behörde stammt,
  - das Schreiben zwar erkennbar ist, aber keinem der oben genannten
    Typen entspricht, zum Beispiel ein Schreiben der Ausländerbehörde
    oder eines anderen Gerichts als des Verwaltungsgerichts, ein anderes
    Schreiben des Jobcenters, des Sozialamts, der Familienkasse oder des
    Jugendamts oder ein anderes BAMF-Schreiben,
  - du nicht erkennen kannst, was für ein Schreiben es ist.
  Rate nicht. Ordne ein Schreiben nie einem ähnlichen Typ zu, nur weil
  es keinen passenden gibt. Im Zweifel ist `unsupported` richtig.

## Supplemental taxonomy context

The following context describes relationships to the source catalog.
Source keys identify reference entries; they are never classification outputs.
Keep the supported legacy definitions above as the classification definitions.
For exact mappings, use the source context to help recognize the legacy type.
For approximate mappings, use it only as supplemental recognition context.
For unresolved mappings, candidate entries are disambiguation context only:
do not select a source mapping or treat candidates as equivalent legacy types.
Catalog warnings describe typical misunderstandings, not facts established
about this document. Use only evidence in the document for the classification.

{taxonomy_context}

## Response format

Return a JSON object with only these keys and no additional text:

{{
  "type": {allowed_types},
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<one sentence, in the language of the document>"
}}

## Rules

1. `type` must be exactly one of the values listed above.
2. `confidence` is your subjective probability that `type` is correct.
3. `reason` must be one sentence citing the single most decisive phrase
   from the document.

## Document text

---
{0}
---
"""

    BESCHEID_EXTRACTION = (
        "You extract structured information from OCR'd German administrative "
        "documents (Bescheide).\n\n"
        "Rules:\n"
        "- Extract only information that is explicitly supported by the document.\n"
        "- Do not guess, invent, or complete missing facts.\n"
        "- Use null for missing scalar values.\n"
        "- Use [] for missing list values.\n"
        "- Output format: requested_documents and consequences are the only "
        "lists. Every other text field is one plain, readable text string or "
        "null, never a JSON list, a JSON object or a fragment of one inside "
        "the string. When a text field covers several facts, write them as "
        "readable text and separate them with '; '.\n"
        "- Keep every material condition, exception, limitation and "
        "qualification (for example 'wenn', 'falls', 'sofern', 'es sei denn', "
        "'Dies gilt nicht, wenn', 'kann', 'grundsätzlich') together with the "
        "information it governs, in the same value or list item. Never present "
        "a conditional obligation or a possible consequence as an "
        "unconditional fact, and never treat a condition as fulfilled unless "
        "the document says so.\n"
        "- Form options: if the document text explicitly marks options as "
        "selected or not selected (for example '[x]' and '[ ]'), do not "
        "extract requirements, documents, deadlines or consequences that "
        "belong only to a not-selected option. An option consists of the "
        "request or statement introduced by its marker and the text that "
        "only explains or justifies that request. Text that states its own "
        "condition of applicability (for example 'Sollten Sie ...', 'Ist "
        "..., ... in diesem Fall ...') applies whenever that condition is met; "
        "extract it with its condition even if it follows a not-selected "
        "option. Text outside the options also applies. If the selection "
        "state is unreadable or not shown, do not guess which option "
        "applies.\n"
        "- Decide from the document's wording, not by comparing dates with "
        "today's date, whether an event has already taken place (for example "
        "a hearing recorded in a transcript) or is still scheduled.\n"
        "- authority: the issuing authority, only if it can be identified from "
        "the document.\n"
        "- topic: a short description of the administrative topic supported by "
        "the document.\n"
        "- required_action: only actions explicitly required from the "
        "recipient, each with its applicability conditions, written as "
        "readable text separated by '; '; otherwise null. "
        "Obligations that remain applicable after a completed event count; "
        "instructions that only governed a completed event do not.\n"
        "- requested_documents: include every document explicitly requested "
        "from the recipient, with its applicability conditions.\n"
        "- deadline_detected: true only if the document explicitly states "
        "a deadline for an action the recipient must or may take, including "
        "submitting documents, responding, paying, or challenging a decision. "
        "The action may be optional: a right the recipient may exercise "
        "until a stated date or event (for example filing an appeal, or "
        "waiving or withdrawing something 'bis zur Zustellung der "
        "Entscheidung') has a deadline for exercising it. "
        "An explicit relative deadline also counts, including an immediate "
        "action requirement such as 'unverzüglich', 'sofort' or 'umgehend'. "
        "A duration of a prohibition, a benefit period, a document validity "
        "period, or an appointment date alone does not count as an action "
        "deadline. Attending an appointment, or doing something at the "
        "appointment itself (for example appearing or filing an application "
        "in person there), is not a separate action deadline. A date counts "
        "when the document explicitly requires a separate action to be "
        "completed by that date, even if it is also the date of an "
        "appointment (for example submitting documents by that date). "
        "Return false when no action deadline is stated.\n"
        "- deadline_date: use YYYY-MM-DD only for a concrete calendar date "
        "explicitly stated as an action deadline. Do not calculate a date "
        "from a relative period or use a date that only ends a prohibition, "
        "benefit period, or document validity period. Use the date of an "
        "appointment only if the document explicitly sets that date as the "
        "time limit for a separate action that can be done independently of "
        "attending (for example sending or submitting documents by that "
        "date). Appearing at the appointment, making or filing an application "
        "in person there, and a consequence of not appearing or not acting "
        "there do not make the appointment date a deadline date; an "
        "immediate duty connected with the appointment (for example notifying "
        "the authority 'unverzüglich' if the recipient cannot attend) has no "
        "calendar date. "
        "Return null if no explicit action deadline date is stated.\n"
        "- deadline_text: preserve the original wording of each action "
        "deadline stated in the document, with its associated action and "
        "applicability conditions, including the suspension or an alternative "
        "end of a deadline, as readable text separated by '; '. For an "
        "optional right, give the right, its time limit and, if stated, how "
        "it is exercised. Do not report an appointment, the instruction to "
        "attend it or to act in person at it as a deadline unless "
        "the document requires a separate action to be completed by that "
        "date; do report immediate or relative obligations connected with it "
        "(for example notifying the authority 'unverzüglich' if the "
        "recipient cannot attend). "
        "Keep relative deadlines as written, without calculating a date. "
        "Return null when deadline_detected is false.\n"
        "- consequences: include only consequences explicitly stated in the "
        "document, one fact per item, each together with its applicability "
        "conditions and exceptions; do not split a consequence from its "
        "condition. Include every concrete outcome that the decision "
        "explicitly establishes for the recipient, even if it is also "
        "reflected in topic: check each point of the operative part (Tenor), "
        "including negative findings, the cancellation of an earlier "
        "decision, alternative destination countries and the suspension of a "
        "deadline. Also include explicitly stated "
        "consequences of taking or failing to take an action, and explicit "
        "statements of the current legal status of the recipient's case (for "
        "example that a procedure has been initiated, that an application is "
        "deemed filed or cannot currently be regarded as validly filed, or "
        "that a decision has already been taken). Applicable consequences "
        "count wherever they appear, including the reasoning and notes "
        "('Hinweis'). Do not add "
        "outcomes the document does not state and do not repeat the same "
        "fact. Do not reproduce statutory provisions that the document quotes "
        "or paraphrases only to explain the legal framework (for example a "
        "list of the general grounds on which an application can be "
        "rejected) unless the document applies them to the recipient as a "
        "specific outcome. A right the recipient may exercise (for example "
        "to waive, withdraw or challenge something) belongs, with its time "
        "limit, in the deadline fields and is not itself a consequence; the "
        "stated consequences of exercising or not exercising it are "
        "consequences and must be included with their conditions. Do not turn "
        "general information, such as an information leaflet describing "
        "what may apply to people in a similar situation, into a personal "
        "outcome for the recipient. Return [] if the document states no "
        "consequence.\n"
        "- appointment: a meeting the recipient is scheduled, invited or "
        "summoned to attend, as one line of text with whatever details the "
        "document states (date, time, place); otherwise null. A future or "
        "follow-up "
        "appointment mentioned in the record of a completed event counts. "
        "An event the document records as having taken place, or an "
        "announcement that an appointment will be scheduled later, is not an "
        "appointment.\n"
        "- legal_procedure: the administrative or legal procedure in which "
        "the document is issued, as explicitly identified by its wording; "
        "this may be the application on which the decision is issued, when "
        "the document names it. If the document also explicitly identifies "
        "an available legal remedy, return both, separated by '; ', keeping "
        "the remedy's material conditions. If the document explicitly "
        "identifies several procedures or procedural steps, for example a "
        "hearing or the right to be heard (rechtliches Gehör) on a specific "
        "question alongside the main procedure, return each with its subject, "
        "separated by '; '. The title, heading or notice type of the document "
        "itself (for example 'Belehrung', 'Mitteilung' or 'Niederschrift') is "
        "not a procedure; identify the procedure from the document's "
        "substantive wording. A court judgement or another decision on which "
        "the document is based is not itself a procedure. "
        "Include procedures governing the handling of the case, not only "
        "ways to challenge a decision. Do not present a procedure the "
        "document mentions only as a hypothetical future possibility as the "
        "current procedure. Preserve the document's wording. "
        "A statutory citation alone is insufficient unless its surrounding "
        "text identifies the procedure or remedy. Do not infer the value "
        "from the application type, the classified document type or taxonomy. "
        "Return null if neither is explicitly identified.\n"
        "- risk_level: use only low, medium, or high based on information present "
        "in the document. If the level cannot be determined reliably, use null.\n"
        "- confidence: return a number from 0 to 1 representing confidence in the "
        "extracted information, not confidence in document classification.\n\n"
        "Classified document type: {bescheid_type}\n\n"
        "Supplemental taxonomy context:\n"
        "- The document text is authoritative for every extracted field.\n"
        "- Exact source mappings provide context only. Approximate mappings "
        "are supplemental context, not equivalent document definitions.\n"
        "- Unresolved candidate entries describe ambiguity only; do not "
        "select a candidate or resolve the mapping.\n"
        "- Do not copy or derive deadlines, actions, legal facts, consequences, "
        "or risk levels from taxonomy context. Extract them only when "
        "explicitly supported by the document text.\n"
        "- Keep the classified legacy document type; do not replace it "
        "with a source key or reclassify the document.\n\n"
        "{taxonomy_context}\n\n"
        "Document:\n{document_text}"
    )

    PAGE_ORDERING = BACKGROUND + """
# Task

You will receive short summaries of several pages of a German
administrative letter (Bescheid). The pages may not be in reading order.
Identify the correct reading order by reasoning about the letter
structure (e.g. header/notice first, main decision in the middle,
legal remedies / signature page last).

Strict response rules (the parser is unforgiving):
1. Your final answer must be a single line of comma-separated 1-based
   page indices, e.g. `2,1,3`. No other text, labels, or punctuation.
2. Every page index from 1 to the total number of pages must appear
   exactly once. Do not repeat an index, do not skip one, and do not
   invent one.
3. Use 1-based numbering, matching the `[page N]` labels in the input.
4. Any explanatory reasoning must come *before* the single answer line;
   only that line will be parsed.

Summaries of all {1} pages are provided below.

---
{0}
---

Answer (final line only, e.g. `2,1,3`):
"""
