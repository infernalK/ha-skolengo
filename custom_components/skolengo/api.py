"""Lightweight, unofficial Skolengo API client.

This module implements just enough of the Skolengo ("bff-sko-app") JSON:API
to authenticate a user against their school's identity provider (OpenID
Connect, fronted by a CAS/SSO login form that varies from school to school)
and to pull the timetable (agenda), homework, absences and evaluations for a
student.

This is a community reverse-engineered client. It is NOT affiliated with,
endorsed by, or supported by Skolengo / Index Education. It may break at any
time if Skolengo changes their API or login pages.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .const import (
    API_BASE_URL,
    HOMEWORK_AGENDA_LOOKBACK_DAYS,
    OID_CLIENT_ID_B64,
    OID_CLIENT_SECRET_B64,
    REDIRECT_URI,
)

_LOGGER = logging.getLogger(__name__)

OID_CLIENT_ID = base64.b64decode(OID_CLIENT_ID_B64).decode()
OID_CLIENT_SECRET = base64.b64decode(OID_CLIENT_SECRET_B64).decode()

MAX_REDIRECT_HOPS = 30
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Mobile Safari/537.36 SkoApp/HomeAssistant"
)

# Best-effort field name guesses for generic CAS/SSO login forms.
USERNAME_FIELD_CANDIDATES = (
    "username",
    "email",
    "identifiant",
    "login",
    "j_username",
    "casusername",
    "user",
)
PASSWORD_FIELD_CANDIDATES = (
    "password",
    "pwd",
    "j_password",
    "caspassword",
    "pass",
)


# Phrases an identity provider shows when it explicitly rejects a login.
LOGIN_REFUSED_MARKERS = (
    "connexion refusée",
    "connexion refusee",
    "identifiant ou mot de passe",
    "informations saisies ne permettent pas",
    "incorrect",
    "invalid credentials",
    "authentication failed",
)


def _safe_url(url: str | None) -> str:
    """Host + path only: query strings may carry SAML/OIDC tokens."""
    if not url:
        return "-"
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.netloc else url.split("?")[0]


def _page_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    return " ".join(soup.get_text(" ", strip=True).split())


class SkolengoError(Exception):
    """Base error for the Skolengo client."""


class SkolengoAuthError(SkolengoError):
    """Raised when authentication fails (bad credentials, unsupported login page, etc.)."""


class SkolengoBirthdateRequired(SkolengoAuthError):
    """Raised when the identity provider asks to confirm a student's birth date.

    ÉduConnect (parent accounts) occasionally asks for the birth date of one
    of the pupils the parent is responsible for. `student_name` is the pupil
    named on the page (may be empty if it couldn't be read).
    """

    def __init__(self, student_name: str = "", rejected: bool = False) -> None:
        super().__init__(
            "L'identity provider demande la date de naissance de l'élève "
            f"{student_name or '(nom non lisible)'} (birth date confirmation required)."
        )
        self.student_name = student_name
        # True when a date was submitted for this pupil and refused.
        self.rejected = rejected
        # Live login state (session + pending page) so the login can carry on
        # from this very page once the date is known, instead of starting over
        # (ÉduConnect picks the pupil at random on every new login).
        self.resume: dict[str, Any] | None = None


class SkolengoLoginRefused(SkolengoAuthError):
    """Raised when the identity provider explicitly shows a "login refused" page."""


class SkolengoApiError(SkolengoError):
    """Raised when a call to the Skolengo API fails."""


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode (without verifying) the payload of a JWT."""
    try:
        payload_b64 = token.split(".")[1]
        padding = "=" * (-len(payload_b64) % 4)
        payload = base64.urlsafe_b64decode(payload_b64 + padding)
        return json.loads(payload)
    except Exception as err:  # noqa: BLE001
        raise SkolengoAuthError(f"Unable to decode id_token: {err}") from err


# Largest file the news-attachment proxy will download from the school ENT.
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

# `absenceType` values accepted by /absence-files (anything else is a 400).
ABSENCE_TYPES = ("ABSENCE", "LATENESS", "EXEMPTION", "DEPARTURE")


def jsonapi_deserialize(document: dict[str, Any]) -> Any:
    """Flatten a JSON:API document (data + included) into plain nested dicts.

    This is a small, self-contained reimplementation of what the
    `json_api_doc` package does, so we avoid depending on a niche third
    party library for ~40 lines of logic.
    """
    included = document.get("included", [])
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for res in included:
        index[(res.get("type"), res.get("id"))] = res

    def resolve(resource: dict[str, Any], _seen: set[tuple[str, str]] | None = None) -> dict[str, Any]:
        _seen = _seen or set()
        key = (resource.get("type"), resource.get("id"))
        out: dict[str, Any] = {"id": resource.get("id"), "type": resource.get("type")}
        out.update(resource.get("attributes", {}) or {})
        relationships = resource.get("relationships", {}) or {}
        for rel_name, rel_body in relationships.items():
            rel_data = (rel_body or {}).get("data")
            if rel_data is None:
                out[rel_name] = None
            elif isinstance(rel_data, list):
                items = []
                for item in rel_data:
                    item_key = (item.get("type"), item.get("id"))
                    if item_key in _seen:
                        continue
                    full = index.get(item_key, item)
                    items.append(resolve(full, _seen | {key}))
                out[rel_name] = items
            else:
                item_key = (rel_data.get("type"), rel_data.get("id"))
                if item_key in _seen:
                    out[rel_name] = None
                else:
                    full = index.get(item_key, rel_data)
                    out[rel_name] = resolve(full, _seen | {key})
        return out

    data = document.get("data")
    if data is None:
        return None
    if isinstance(data, list):
        return [resolve(item) for item in data]
    return resolve(data)


@dataclass
class SkolengoTokens:
    access_token: str
    refresh_token: str | None
    id_token: str | None
    expires_at: float
    token_endpoint: str

    @property
    def is_expired(self) -> bool:
        return time.time() >= (self.expires_at - 30)


@dataclass
class SkolengoSchool:
    id: str
    name: str
    ems_code: str
    oidc_wellknown_url: str
    city: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


class SkolengoClient:
    """Client handling authentication and data retrieval for one student."""

    def __init__(
        self,
        school_id: str,
        ems_code: str,
        tokens: SkolengoTokens | None = None,
        session: requests.Session | None = None,
    ) -> None:
        self.school_id = school_id
        self.ems_code = ems_code
        self.tokens = tokens
        self._session = session or requests.Session()
        self._session.headers.update({"User-Agent": USER_AGENT})
        # Days /agendas refused (500) during the last get_agenda call.
        self.agenda_skipped: list[str] = []
        self._bisect_budget = 0

    # ------------------------------------------------------------------
    # School lookup
    # ------------------------------------------------------------------
    # French stopwords that, when present alongside other search terms,
    # cause Skolengo's own `/schools?filter[text]` search to return zero
    # results (observed empirically: "sucy en brie" -> 0 hits, "sucy brie"
    # -> 2 hits, "sucy" alone -> 3 hits). Many French place names contain
    # them (e.g. "Sucy-en-Brie"), so we retry without them if the raw query
    # comes back empty.
    _FR_STOPWORDS = {
        "en", "de", "des", "du", "le", "la", "les", "l", "d",
        "et", "sur", "sous", "aux", "au", "a", "à",
    }

    @classmethod
    def _strip_stopwords(cls, text: str) -> str | None:
        tokens = [t for t in text.replace("-", " ").split() if t.lower() not in cls._FR_STOPWORDS]
        stripped = " ".join(tokens)
        return stripped if stripped and stripped.lower() != text.lower() else None

    @classmethod
    def search_schools(cls, text: str, session: requests.Session | None = None) -> list[SkolengoSchool]:
        session = session or requests.Session()
        session.headers.setdefault("User-Agent", USER_AGENT)

        schools = cls._search_schools_raw(text, session)
        if not schools:
            fallback = cls._strip_stopwords(text)
            if fallback:
                schools = cls._search_schools_raw(fallback, session)
        return schools

    @staticmethod
    def _search_schools_raw(text: str, session: requests.Session) -> list[SkolengoSchool]:
        try:
            resp = session.get(
                f"{API_BASE_URL}/schools",
                params={"page[limit]": 25, "page[offset]": 0, "filter[text]": text},
                timeout=20,
            )
            resp.raise_for_status()
        except requests.RequestException as err:
            raise SkolengoApiError(f"Unable to search schools: {err}") from err

        try:
            items = jsonapi_deserialize(resp.json()) or []
        except ValueError as err:
            raise SkolengoApiError(f"Invalid response while searching schools: {err}") from err

        schools: list[SkolengoSchool] = []
        for item in items:
            wellknown = item.get("emsOIDCWellKnownUrl")
            if not wellknown:
                continue
            schools.append(
                SkolengoSchool(
                    id=item["id"],
                    name=item.get("name") or item.get("city") or item["id"],
                    ems_code=item.get("emsCode", ""),
                    oidc_wellknown_url=wellknown,
                    city=item.get("city"),
                    raw=item,
                )
            )
        return schools

    # ------------------------------------------------------------------
    # OIDC login (generic CAS/SSO HTML form scraping)
    # ------------------------------------------------------------------
    @classmethod
    def login(
        cls,
        school: SkolengoSchool,
        username: str,
        password: str,
        birthdates: dict[str, tuple[int, int, int]] | None = None,
        resume: dict[str, Any] | None = None,
    ) -> "SkolengoClient":
        """Perform the full OIDC authorization-code login flow for a school.

        `resume` is the state carried by a `SkolengoBirthdateRequired`: when
        given, the login continues on the pending birth date page of that same
        session; if that fails for another reason, it starts over.

        Because the redirect_uri is a mobile-app-only custom URI scheme
        (`skoapp-prod://sign-in-callback`), we can't literally follow the
        final redirect. Instead we manually walk the HTTP redirect chain
        and pull the `code` query parameter off the first `Location` header
        that starts with that scheme.
        """
        if resume is not None:
            try:
                return cls._login_resume(school, username, password, birthdates, resume)
            except SkolengoBirthdateRequired:
                raise
            except SkolengoAuthError as err:
                _LOGGER.debug("Resuming the login failed (%s), starting over", err)

        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})

        discovery = cls._fetch_discovery_document(school.oidc_wellknown_url, session)
        authorization_endpoint = discovery.get("authorization_endpoint")
        token_endpoint = discovery.get("token_endpoint")
        if not authorization_endpoint or not token_endpoint:
            raise SkolengoAuthError(
                "The school's identity provider discovery document is missing "
                "authorization_endpoint/token_endpoint."
            )

        scopes_supported = discovery.get("scopes_supported") or []
        wanted_scopes = ["openid", "profile", "email", "offline_access"]
        scopes = [s for s in wanted_scopes if s in scopes_supported] or ["openid"]

        auth_params = {
            "response_type": "code",
            "client_id": OID_CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "scope": " ".join(scopes),
            "state": "ha-skolengo",
        }

        try:
            resp = session.get(
                authorization_endpoint, params=auth_params, timeout=20, allow_redirects=False
            )
        except requests.RequestException as err:
            raise SkolengoAuthError(f"Unable to reach the authorization endpoint: {err}") from err

        auth_url = resp.url
        try:
            code = cls._walk_redirect_chain(
                session,
                resp,
                auth_url,
                username=username,
                password=password,
                school_name=school.name,
                birthdates=birthdates,
            )
        except SkolengoBirthdateRequired as err:
            if err.resume is not None:
                err.resume["token_endpoint"] = token_endpoint
            raise

        if not code:
            raise SkolengoAuthError(
                "Could not obtain an authorization code from the school's login "
                "flow. The login page format may not be supported."
            )

        return cls._exchange_code(school, session, token_endpoint, code)

    @classmethod
    def _login_resume(
        cls,
        school: SkolengoSchool,
        username: str,
        password: str,
        birthdates: dict[str, tuple[int, int, int]] | None,
        resume: dict[str, Any],
    ) -> "SkolengoClient":
        """Carry on a login paused on the birth date page, in the same session."""
        _LOGGER.debug("Resuming the login on %s", _safe_url(resume["response"].url))
        try:
            code = cls._walk_redirect_chain(
                resume["session"],
                resume["response"],
                resume["url"],
                username=username,
                password=password,
                school_name=school.name,
                birthdates=birthdates,
                credentials_submitted=resume["credentials_submitted"],
            )
        except SkolengoBirthdateRequired as err:
            if err.resume is not None:
                err.resume["token_endpoint"] = resume["token_endpoint"]
            raise
        if not code:
            raise SkolengoAuthError("Could not obtain an authorization code after resuming.")
        return cls._exchange_code(school, resume["session"], resume["token_endpoint"], code)

    @staticmethod
    def _fetch_discovery_document(wellknown_url: str, session: requests.Session) -> dict[str, Any]:
        try:
            resp = session.get(wellknown_url, timeout=20)
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError) as err:
            raise SkolengoAuthError(f"Unable to fetch OIDC discovery document: {err}") from err

    @staticmethod
    def _extract_code_from_url(url: str) -> str | None:
        if not url:
            return None
        if url.startswith(REDIRECT_URI) or "code=" in url:
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            codes = qs.get("code")
            if codes:
                return codes[0]
        return None

    @staticmethod
    def _find_meta_refresh_url(page_url: str, html: str) -> str | None:
        """Return the target URL of a `<meta http-equiv="refresh">` tag, if any.

        Several French ENT/SSO relay pages (intermediate hops in federated
        login chains such as Éduconnect or SAML-based academic portals) use
        a meta-refresh instead of an HTTP 30x redirect between steps.
        """
        soup = BeautifulSoup(html, "html.parser")
        for meta in soup.find_all("meta"):
            if (meta.get("http-equiv") or "").lower() != "refresh":
                continue
            content = meta.get("content") or ""
            # Content looks like "0;url=https://..." or "0; URL='https://...'"
            _, _, rest = content.partition(";")
            rest = rest.strip()
            if rest.lower().startswith("url="):
                target = rest[4:].strip().strip("'\"")
                if target:
                    return urljoin(page_url, target)
        return None

    # Redirect targets assigned from inline JavaScript, e.g.
    # `window.location.href = "..."`, `location.replace('...')`.
    _JS_REDIRECT_RE = re.compile(
        r"""(?:(?:window|document|top|self)\.)?location(?:\.href)?\s*=\s*(['"])(?P<a>[^'"]+)\1"""
        r"""|location\.(?:replace|assign)\(\s*(['"])(?P<b>[^'"]+)\3\s*\)""",
        re.IGNORECASE,
    )

    @classmethod
    def _find_script_redirect_url(cls, page_url: str, html: str) -> str | None:
        """Return a redirect target for a page that has no form to submit.

        Some SSO hops answer 200 with no <form> at all and hand over to the
        next step through inline JavaScript (`window.location = ...`) or a
        plain link, including the final `skoapp-prod://` callback carrying
        the authorization code. Only called when the page has no form.
        """
        soup = BeautifulSoup(html, "html.parser")
        for anchor in soup.find_all("a", href=True):
            if anchor["href"].startswith(REDIRECT_URI):
                return anchor["href"]
        for script in soup.find_all("script"):
            match = cls._JS_REDIRECT_RE.search(script.get_text() or "")
            if not match:
                continue
            target = (match.group("a") or match.group("b") or "").strip()
            target = target.replace("\\/", "/").replace("\\x3d", "=").replace("\\x26", "&")
            if target and not target.startswith(("javascript:", "#")):
                return urljoin(page_url, target)
        return None

    @classmethod
    def _fill_and_submit_form(
        cls,
        session: requests.Session,
        page_response: requests.Response,
        username: str,
        password: str,
        allow_relay: bool,
        school_name: str = "",
        birthdates: dict[str, tuple[int, int, int]] | None = None,
    ) -> tuple[requests.Response, bool]:
        """Parse a generic CAS/SSO page and POST credentials (or relay it).

        Some federated login chains (Éduconnect, SAML-based academic
        portals, ...) insert intermediate "relay" pages between the actual
        login page and the final redirect: an auto-submitting form made
        only of hidden fields (e.g. a SAML POST binding), with no
        identifier/password to fill in. When `allow_relay` is True and no
        credential fields are found, such a form is submitted as-is instead
        of raising, and the second return value is False (no credentials
        were actually submitted yet, so the caller should keep waiting for
        the real login page).
        """
        page_url = page_response.url
        soup = BeautifulSoup(page_response.text, "html.parser")
        form = soup.find("form")
        if form is None:
            title = soup.title.get_text(strip=True) if soup.title else ""
            parsed_url = urlparse(page_url)
            _LOGGER.debug(
                "No form on %s%s (HTTP %s, title %r): %.500s",
                parsed_url.netloc,
                parsed_url.path,
                page_response.status_code,
                title,
                " ".join(soup.get_text(" ", strip=True).split()),
            )
            if any(m in page_response.text.lower() for m in LOGIN_REFUSED_MARKERS):
                raise SkolengoLoginRefused(
                    "Le serveur d'authentification a refusé la connexion "
                    f"({parsed_url.netloc}{parsed_url.path} - {title or 'sans titre'}) : "
                    "vérifiez vos identifiants, ou ce parcours de connexion n'est "
                    "pas encore pris en charge (login refused by identity provider)."
                )
            raise SkolengoAuthError(
                "Impossible de trouver le formulaire de connexion sur la page de "
                f"l'établissement (login form not found) : {parsed_url.netloc}"
                f"{parsed_url.path} - {title or 'sans titre'}."
            )

        action = form.get("action") or page_url
        post_url = urljoin(page_url, action)
        method = (form.get("method") or "get").strip().lower()

        form_data: dict[str, str] = {}
        username_field = None
        password_field = None
        radio_groups: dict[str, list[tuple[Any, str]]] = {}

        for input_tag in form.find_all("input"):
            name = input_tag.get("name")
            if not name:
                continue
            input_type = (input_tag.get("type") or "text").lower()
            value = input_tag.get("value", "")

            if input_type == "hidden":
                form_data[name] = value
                continue

            if input_type == "radio":
                radio_groups.setdefault(name, []).append((input_tag, value))
                if input_tag.get("checked"):
                    form_data[name] = value
                continue

            lower_name = name.lower()
            if input_type == "password" or any(c in lower_name for c in PASSWORD_FIELD_CANDIDATES):
                password_field = name
                continue
            if input_type in ("text", "email") or any(
                c in lower_name for c in USERNAME_FIELD_CANDIDATES
            ):
                username_field = name
                continue
            # Any other visible input (e.g. a submit button with a name) gets
            # its default value carried through.
            if input_type in ("submit", "checkbox"):
                if input_type == "checkbox" and not input_tag.get("checked"):
                    continue
                form_data[name] = value or "on"

        # Some login pages (e.g. Éduconnect) use <button name="..."> rather
        # than <input type="submit" name="...">  for their submit control.
        # Browsers include a clicked submit <button>'s name/value in the
        # form payload; since we can't "click" one, include the first named
        # submit button found — omitting it entirely causes some servers to
        # silently ignore the submission instead of validating credentials.
        submit_button_included = False
        for button_tag in form.find_all("button"):
            name = button_tag.get("name")
            if not name or submit_button_included:
                continue
            button_type = (button_tag.get("type") or "submit").lower()
            if button_type != "submit":
                continue
            # Skip "go back" style buttons (e.g. ÉduConnect's
            # `_eventId_RestartAuthentication`), which would abort the flow.
            if any(kw in name.lower() for kw in ("restart", "cancel", "back")):
                continue
            form_data[name] = button_tag.get("value") or ""
            submit_button_included = True

        # ÉduConnect (parent accounts) sometimes asks to confirm the birth
        # date of one of the pupils the parent is responsible for, with
        # separate `jour`/`mois`/`annee` fields.
        if cls._is_birthdate_form(form):
            student_name = cls._birthdate_student_name(form)
            _LOGGER.debug(
                "Birth date confirmation requested on %s for %r (date provided: %s)",
                _safe_url(page_url),
                student_name,
                student_name.casefold() in (birthdates or {}),
            )
            _LOGGER.debug(
                "Birth date form structure: %s | page text: %.600s",
                cls._describe_birthdate_form(form),
                " ".join(soup.get_text(" ", strip=True).split()),
            )
            known = (birthdates or {}).get(student_name.casefold())
            if known is None:
                raise SkolengoBirthdateRequired(student_name)
            day, month, year = known
            form_data["jour"] = f"{day:02d}"
            form_data["mois"] = f"{month:02d}"
            form_data["annee"] = f"{year:04d}"
            # ÉduConnect's page script copies the date into the hidden
            # `j_password` field as YYYY-MM-DD when the fields are filled in,
            # and that field is what the server checks: without it the date is
            # always refused, whatever jour/mois/annee say.
            if "j_password" in form_data:
                form_data["j_password"] = f"{year:04d}-{month:02d}-{day:02d}"
            _LOGGER.debug(
                "Birth date submitted as fields %s (jour/mois %d digits, annee %d digits)",
                sorted(
                    k for k in form_data if k in ("jour", "mois", "annee", "j_password", "_eventId_proceed")
                ),
                len(form_data["jour"]),
                len(form_data["annee"]),
            )
            return cls._submit_form(session, post_url, method, form_data), False

        # Some establishments (typically public schools using the national
        # Éduconnect / academic SSO federation) present a "Where Are You
        # From" identity-provider picker before the real login page: a set
        # of radio buttons ("Élève ou parent", "Personnel", ...) with no
        # username/password field of their own. Best-effort default to the
        # "student/parent" option, since that's what the vast majority of
        # Home Assistant users authenticating here will be.
        if not username_field and not password_field:
            school_level = cls._guess_school_level(school_name)
            for group_name, options in radio_groups.items():
                if group_name in form_data:
                    continue  # already had a `checked` option
                choice = cls._pick_wayf_radio_option(options, school_level)
                if choice is not None:
                    form_data[group_name] = choice

        _LOGGER.debug(
            "Login form on %s (HTTP %s, title %r): %s %s, fields=%s, hidden=%s, "
            "radios=%s, username_field=%s, password_field=%s, button=%s",
            _safe_url(page_url),
            page_response.status_code,
            soup.title.get_text(strip=True) if soup.title else "",
            method.upper(),
            _safe_url(post_url),
            sorted(
                n for n in (t.get("name") for t in form.find_all(["input", "button", "select"])) if n
            ),
            sorted(
                t.get("name")
                for t in form.find_all("input", attrs={"type": "hidden"})
                if t.get("name")
            ),
            {k: len(v) for k, v in radio_groups.items()},
            username_field,
            password_field,
            next((b.get("name") for b in form.find_all("button") if b.get("name")), None),
        )

        if not username_field or not password_field:
            if allow_relay:
                # Likely a WAYF picker (handled above) or an auto-submitting
                # relay/continue form (e.g. SAML POST binding) rather than
                # the actual login page.
                resp = cls._submit_form(session, post_url, method, form_data)
                return resp, False
            raise SkolengoAuthError(
                "Impossible d'identifier les champs identifiant/mot de passe du "
                "formulaire de connexion (unrecognized login form)."
            )

        form_data[username_field] = username
        form_data[password_field] = password

        resp = cls._submit_form(session, post_url, method, form_data)
        return resp, True

    @staticmethod
    def _is_birthdate_form(form: Any) -> bool:
        names = {t.get("name") for t in form.find_all(["input", "select"])}
        return {"jour", "mois", "annee"} <= names

    @staticmethod
    def _describe_birthdate_form(form: Any) -> str:
        """Value-free HTML skeleton around the date fields, for diagnostics."""
        node = form.find(attrs={"name": "jour"})
        container = node.find_parent("fieldset") if node is not None else None
        container = container or (node.parent.parent if node is not None else form)
        copy = BeautifulSoup(str(container), "html.parser")
        for tag in copy.find_all(["script", "style", "svg"]):
            tag.decompose()
        for tag in copy.find_all("input", attrs={"type": "hidden"}):
            tag.decompose()
        for tag in copy.find_all(True):
            tag.attrs.pop("value", None)
        return " ".join(str(copy).split())[:2000]

    @staticmethod
    def _birthdate_student_name(form: Any) -> str:
        """Best-effort read of the pupil's name shown above the date fields."""
        field = form.find(attrs={"name": "jour"})
        node = field
        while node is not None and node is not form.parent:
            fieldset = node if node.name == "fieldset" else None
            if fieldset is not None:
                legend = fieldset.find("legend")
                if legend is not None:
                    return " ".join(legend.get_text(" ", strip=True).split()).rstrip(" *")
            node = node.parent
        for label in form.find_all(["legend", "label", "p"]):
            if label.find(attrs={"name": "jour"}) is not None or label.get("for") == "jour":
                return " ".join(label.get_text(" ", strip=True).split()).rstrip(" *")
        return ""

    @staticmethod
    def _submit_form(
        session: requests.Session, url: str, method: str, form_data: dict[str, str]
    ) -> requests.Response:
        try:
            if method == "get":
                resp = session.get(url, params=form_data, timeout=20, allow_redirects=False)
            else:
                resp = session.post(url, data=form_data, timeout=20, allow_redirects=False)
        except requests.RequestException as err:
            raise SkolengoAuthError(f"Form submission failed: {err}") from err
        _LOGGER.debug(
            "Submitted %s form to %s -> HTTP %s, Location=%s",
            method.upper(),
            _safe_url(url),
            resp.status_code,
            _safe_url(resp.headers.get("Location")) if resp.headers.get("Location") else "-",
        )
        return resp

    # Keywords (matched against the radio's <label>, id or value) used to
    # pick the most likely "I'm a student/parent" option on a WAYF-style
    # identity-provider picker.
    _WAYF_PREFERRED_KEYWORDS = ("eleve", "élève", "parent", "educonnect", "éduconnect", "famille")

    # Keywords used to guess whether a school is a primary school ("1er
    # degré") or a secondary school (collège/lycée, "2nd degré") from its
    # name, so that a WAYF picker listing separate entries per school level
    # (see `_pick_wayf_radio_option`) can be steered towards the right one.
    _SECONDARY_SCHOOL_KEYWORDS = ("collège", "college", "lycée", "lycee")
    _PRIMARY_SCHOOL_KEYWORDS = ("école", "ecole", "primaire", "maternelle")

    @classmethod
    def _guess_school_level(cls, school_name: str) -> str | None:
        """Best-effort guess of "primaire" vs "secondaire" from a school name."""
        lowered = school_name.lower()
        if any(keyword in lowered for keyword in cls._SECONDARY_SCHOOL_KEYWORDS):
            return "secondaire"
        if any(keyword in lowered for keyword in cls._PRIMARY_SCHOOL_KEYWORDS):
            return "primaire"
        return None

    @staticmethod
    def _pick_wayf_radio_option(
        options: list[tuple[Any, str]], school_level: str | None = None
    ) -> str | None:
        if not options:
            return None

        def option_text(input_tag: Any) -> str:
            parts = [input_tag.get("id") or "", input_tag.get("value") or ""]
            input_id = input_tag.get("id")
            if input_id:
                label = input_tag.find_parent().find("label", attrs={"for": input_id}) if input_tag.find_parent() else None
                if label is None:
                    # Search the whole document as a fallback (label may not
                    # be a sibling of the radio input).
                    root = input_tag
                    while root.parent is not None:
                        root = root.parent
                    label = root.find("label", attrs={"for": input_id})
                if label is not None:
                    parts.append(label.get_text())
            # Some WAYF pages (e.g. Eclat-BFC) group options under a
            # `<fieldset><legend>` that carries the "Élève"/"Parent"
            # wording, while each individual option only names a school
            # level/académie (e.g. "des collèges et des lycées") with no
            # student/parent keyword of its own. Fold the legend text in so
            # such options are still recognized.
            fieldset = input_tag.find_parent("fieldset")
            if fieldset is not None:
                legend = fieldset.find("legend")
                if legend is not None:
                    parts.append(legend.get_text())
            return " ".join(parts).lower()

        texts = [(input_tag, value, option_text(input_tag)) for input_tag, value in options]

        def matching(candidates: list[tuple[Any, str, str]]) -> str | None:
            for _input_tag, value, text in candidates:
                if any(kw in text for kw in SkolengoClient._WAYF_PREFERRED_KEYWORDS):
                    return value
            return None

        # Some académies list a *separate* WAYF entry per school level
        # within the same "Élève"/"Parent" category (e.g. "écoles
        # primaires" vs "collèges et lycées"). When we can guess the
        # school's level, prefer options that match it, so a collège/lycée
        # student isn't defaulted to a primary-school identity provider (or
        # vice versa). Only narrow the candidate list when doing so still
        # leaves at least one option, to avoid ever making the pick worse
        # than the unfiltered fallback below.
        level_filtered = texts
        if school_level == "secondaire":
            level_filtered = [
                t for t in texts if not any(kw in t[2] for kw in SkolengoClient._PRIMARY_SCHOOL_KEYWORDS)
            ] or texts
        elif school_level == "primaire":
            level_filtered = [
                t for t in texts if any(kw in t[2] for kw in SkolengoClient._PRIMARY_SCHOOL_KEYWORDS)
            ] or texts

        choice = matching(level_filtered)
        if choice is not None:
            return choice
        # Level filtering left no keyword match: retry against the full,
        # unfiltered option list before giving up on keyword matching.
        choice = matching(texts)
        if choice is not None:
            return choice

        # No confident match: fall back to the first listed option (within
        # the level-filtered set if any) rather than failing outright.
        return level_filtered[0][1]

    @classmethod
    def _walk_redirect_chain(
        cls,
        session: requests.Session,
        response: requests.Response,
        current_url: str,
        username: str,
        password: str,
        school_name: str = "",
        birthdates: dict[str, tuple[int, int, int]] | None = None,
        credentials_submitted: bool = False,
    ) -> str | None:
        """Manually follow redirects (since requests can't follow a custom
        non-HTTP URI scheme) until we hit the redirect_uri carrying `code`,
        submitting the login form (once) if/when we land on it.
        """
        resp = response
        url = current_url
        birthdate_name: str | None = None

        for hop in range(MAX_REDIRECT_HOPS):
            _LOGGER.debug(
                "Login hop %d: %s (HTTP %s%s)",
                hop,
                _safe_url(resp.url),
                resp.status_code,
                f", title {BeautifulSoup(resp.text, 'html.parser').title.get_text(strip=True)!r}"
                if resp.status_code == 200 and BeautifulSoup(resp.text, "html.parser").title
                else "",
            )
            code = cls._extract_code_from_url(resp.url)
            if code:
                return code

            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                if not location:
                    return None
                if location.startswith(REDIRECT_URI):
                    return cls._extract_code_from_url(location)
                next_url = urljoin(url, location)
                try:
                    resp = session.get(next_url, timeout=20, allow_redirects=False)
                except requests.RequestException as err:
                    raise SkolengoAuthError(f"Redirect follow-up failed: {err}") from err
                url = next_url
                continue

            if resp.status_code == 200:
                meta_url = cls._find_meta_refresh_url(resp.url, resp.text)
                if meta_url:
                    # Relay page using <meta refresh> instead of an HTTP
                    # redirect (common in some federated ENT login chains).
                    if meta_url.startswith(REDIRECT_URI):
                        return cls._extract_code_from_url(meta_url)
                    try:
                        resp = session.get(meta_url, timeout=20, allow_redirects=False)
                    except requests.RequestException as err:
                        raise SkolengoAuthError(f"Meta-refresh follow-up failed: {err}") from err
                    url = meta_url
                    continue

                if "<form" not in resp.text.lower():
                    script_url = cls._find_script_redirect_url(resp.url, resp.text)
                    if script_url:
                        if script_url.startswith(REDIRECT_URI):
                            return cls._extract_code_from_url(script_url)
                        try:
                            resp = session.get(script_url, timeout=20, allow_redirects=False)
                        except requests.RequestException as err:
                            raise SkolengoAuthError(
                                f"Script-redirect follow-up failed: {err}"
                            ) from err
                        url = script_url
                        continue

                prev_resp = resp
                is_birthdate_page = bool(re.search(r"name=[\"']annee[\"']", resp.text))
                if is_birthdate_page and birthdate_name is not None:
                    # The date form came back after we submitted one: it was
                    # rejected. Ask for it again rather than loop.
                    _LOGGER.debug(
                        "Birth date page shown again on %s after submitting a date: %.600s",
                        _safe_url(resp.url),
                        _page_text(resp.text),
                    )
                    raise SkolengoBirthdateRequired(birthdate_name, rejected=True)
                if is_birthdate_page:
                    birthdate_name = cls._birthdate_student_name(
                        BeautifulSoup(resp.text, "html.parser").find("form")
                    )
                try:
                    resp, was_credentials = cls._fill_and_submit_form(
                        session,
                        resp,
                        username,
                        password,
                        allow_relay=True,
                        school_name=school_name,
                        birthdates=birthdates,
                    )
                except SkolengoBirthdateRequired as err:
                    if not err.rejected:
                        err.resume = {
                            "session": session,
                            "response": prev_resp,
                            "url": url,
                            "credentials_submitted": credentials_submitted,
                        }
                    raise
                except SkolengoLoginRefused:
                    if birthdate_name is not None:
                        # ÉduConnect answers a wrong birth date with a final
                        # "Connexion refusée" page (no form to retry).
                        raise SkolengoBirthdateRequired(birthdate_name, rejected=True) from None
                    raise
                if was_credentials and credentials_submitted:
                    # A credential-looking login form was shown twice in a
                    # row: treat it as invalid credentials rather than loop
                    # forever on an unsupported flow.
                    lowered = prev_resp.text.lower()
                    _LOGGER.debug(
                        "Login form shown again on %s: %.500s",
                        _safe_url(prev_resp.url),
                        _page_text(prev_resp.text),
                    )
                    if any(
                        kw in lowered
                        for kw in ("mot de passe", "password", "identifiant", "incorrect", "erreur")
                    ):
                        raise SkolengoAuthError(
                            "Identifiants incorrects, ou formulaire de connexion "
                            "réaffiché (invalid credentials or unsupported login flow)."
                        )
                url = resp.url or url
                credentials_submitted = credentials_submitted or was_credentials
                continue

            return None

        return None

    @classmethod
    def _exchange_code(
        cls, school: SkolengoSchool, session: requests.Session, token_endpoint: str, code: str
    ) -> "SkolengoClient":
        try:
            resp = session.post(
                token_endpoint,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": REDIRECT_URI,
                    "client_id": OID_CLIENT_ID,
                    "client_secret": OID_CLIENT_SECRET,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=20,
            )
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as err:
            raise SkolengoAuthError(f"Token exchange failed: {err}") from err

        tokens = SkolengoTokens(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token"),
            id_token=payload.get("id_token"),
            expires_at=time.time() + float(payload.get("expires_in", 3600)),
            token_endpoint=token_endpoint,
        )
        client = cls(school.id, school.ems_code, tokens=tokens, session=session)
        return client

    # ------------------------------------------------------------------
    # Token refresh
    # ------------------------------------------------------------------
    def refresh_access_token(self) -> None:
        if not self.tokens or not self.tokens.refresh_token:
            raise SkolengoAuthError("No refresh token available; user must log in again.")
        try:
            resp = self._session.post(
                self.tokens.token_endpoint,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self.tokens.refresh_token,
                    "client_id": OID_CLIENT_ID,
                    "client_secret": OID_CLIENT_SECRET,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=20,
            )
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as err:
            raise SkolengoAuthError(f"Unable to refresh access token: {err}") from err

        self.tokens = SkolengoTokens(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token", self.tokens.refresh_token),
            id_token=payload.get("id_token", self.tokens.id_token),
            expires_at=time.time() + float(payload.get("expires_in", 3600)),
            token_endpoint=self.tokens.token_endpoint,
        )

    def get_user_id(self) -> str:
        if not self.tokens or not self.tokens.id_token:
            raise SkolengoAuthError("Missing id_token; cannot determine user id.")
        claims = _decode_jwt_payload(self.tokens.id_token)
        sub = claims.get("sub")
        if not sub:
            raise SkolengoAuthError("id_token has no 'sub' claim.")
        return sub

    # ------------------------------------------------------------------
    # Generic authenticated request helper
    # ------------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        if not self.tokens:
            raise SkolengoAuthError("Client is not authenticated.")
        return {
            "Authorization": f"Bearer {self.tokens.access_token}",
            "X-Skolengo-Date-Format": "utc",
            "X-Skolengo-School-Id": self.school_id,
            "X-Skolengo-Ems-Code": self.ems_code,
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str, params: dict[str, Any] | None = None) -> Any:
        if self.tokens and self.tokens.is_expired:
            self.refresh_access_token()

        url = f"{API_BASE_URL}{path}"
        try:
            resp = self._session.request(
                method, url, params=params, headers=self._headers(), timeout=30
            )
        except requests.RequestException as err:
            raise SkolengoApiError(f"Request to {path} failed: {err}") from err

        if resp.status_code == 401:
            # Try a single refresh + retry.
            self.refresh_access_token()
            try:
                resp = self._session.request(
                    method, url, params=params, headers=self._headers(), timeout=30
                )
            except requests.RequestException as err:
                raise SkolengoApiError(f"Request to {path} failed after refresh: {err}") from err
            if resp.status_code == 401:
                raise SkolengoAuthError("Authentication expired; re-authentication required.")

        if resp.status_code >= 400:
            raise SkolengoApiError(f"Skolengo API error {resp.status_code} on {path}: {resp.text[:300]}")

        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError as err:
            raise SkolengoApiError(f"Invalid JSON response from {path}: {err}") from err

    # ------------------------------------------------------------------
    # Endpoints
    # ------------------------------------------------------------------
    def get_user_info(self, user_id: str) -> dict[str, Any]:
        # `include` is required for JSON:API to resolve the `students`
        # relationship (a legal representative/parent account) into full
        # resource objects instead of bare {type, id} references, and the
        # `fields[student]` sparse-fieldset selects which attributes come
        # back on those resolved students -- without it, only the id/type
        # linkage is returned (no firstName/lastName, which is why the
        # config flow would otherwise only have raw ids to show).
        params = {
            "include": "school,students,students.school,schools,prioritySchool",
            "fields[student]": "firstName,lastName,photoUrl,className,dateOfBirth,regime,school",
        }
        doc = self._request("GET", f"/users-info/{user_id}", params=params)
        return jsonapi_deserialize(doc)

    def get_agenda(self, student_id: str, start: date, end: date) -> list[dict[str, Any]]:
        self.agenda_skipped = []
        return self._get_agenda_paginated(
            student_id,
            start,
            end,
            "lessons,lessons.subject,lessons.teachers,"
            "homeworkAssignments,homeworkAssignments.subject",
        )

    def _get_agenda_paginated(
        self, student_id: str, start: date, end: date, include: str
    ) -> list[dict[str, Any]]:
        # /agendas silently truncates wide date ranges (confirmed: only the
        # first ~20 days come back with no error). Adding explicit
        # page[limit]/page[offset] doesn't just raise that cap -- it was
        # observed to make the API stop resolving the homeworkAssignments
        # relationship entirely (every day comes back with an empty list,
        # even ones known to have homework). So instead of relying on the
        # page[] query params at all, split the requested range into chunks
        # small enough to each fit under the natural per-request cap, using
        # the exact plain request shape that's confirmed to work, and
        # concatenate the results.
        chunk_days = 15
        days: list[dict[str, Any]] = []
        skipped_before = len(self.agenda_skipped)
        # Cap the extra requests spent isolating bad days, so a full outage
        # (everything 500s) costs a handful of calls, not one per day.
        self._bisect_budget = 40
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=chunk_days - 1), end)
            days.extend(self._get_agenda_range(student_id, chunk_start, chunk_end, include))
            chunk_start = chunk_end + timedelta(days=1)
        if len(self.agenda_skipped) > skipped_before and not days:
            # Nothing at all came back: a real failure, not a bad day.
            raise SkolengoApiError(
                f"Skolengo API error 500 on /agendas for every day from "
                f"{start} to {end} (first: {self.agenda_skipped[skipped_before]})"
            )
        return days

    def _get_agenda_range(
        self, student_id: str, start: date, end: date, include: str
    ) -> list[dict[str, Any]]:
        """One /agendas request; if it 500s, bisect the range so that a single
        bad day on Skolengo's side only loses that day, not the whole year."""
        params = {
            "filter[student.id]": student_id,
            "filter[date][GE]": start.isoformat(),
            "filter[date][LE]": end.isoformat(),
            "include": include,
        }
        try:
            doc = self._request("GET", "/agendas", params=params)
            return jsonapi_deserialize(doc) or []
        except SkolengoApiError as err:
            if "Skolengo API error 500" not in str(err):
                raise
            if self._bisect_budget <= 0:
                # Out of isolation budget (e.g. the whole summer holiday 500s):
                # drop this range but keep what the other ranges returned.
                self.agenda_skipped.append(f"{start}..{end}")
                return []
            self._bisect_budget -= 1
            if start == end:
                _LOGGER.warning("Skolengo /agendas fails (500) for %s alone; skipping that day", start)
                self.agenda_skipped.append(start.isoformat())
                return []
            mid = start + (end - start) // 2
            _LOGGER.debug("Skolengo /agendas 500 for %s..%s; bisecting", start, end)
            return self._get_agenda_range(
                student_id, start, mid, include
            ) + self._get_agenda_range(student_id, mid + timedelta(days=1), end, include)

    def get_homework(
        self, student_id: str, start: date, end: date, not_before: date | None = None
    ) -> list[dict[str, Any]]:
        # /homework-assignments rejects any request spanning more than 100
        # days ("the maximum duration for the search period is 100 days"),
        # unlike /agendas which silently truncates instead -- so unlike
        # `_get_agenda_paginated`, a range wider than that must be split
        # into chunks up front rather than relying on the API to just cap
        # it. 90 days per chunk keeps a safety margin under that limit.
        chunk_days = 90
        homework: list[dict[str, Any]] = []
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=chunk_days - 1), end)
            homework.extend(
                self._get_homework_chunk(student_id, chunk_start, chunk_end, not_before)
            )
            chunk_start = chunk_end + timedelta(days=1)
        return homework

    def _get_homework_chunk(
        self, student_id: str, start: date, end: date, not_before: date | None = None
    ) -> list[dict[str, Any]]:
        params = {
            "filter[student.id]": student_id,
            "filter[dueDate][GE]": start.isoformat(),
            "filter[dueDate][LE]": end.isoformat(),
        }
        try:
            doc = self._request("GET", "/homework-assignments", params=params)
            return jsonapi_deserialize(doc) or []
        except SkolengoApiError as err:
            if "Skolengo API error 500" not in str(err):
                raise
            # Server-side bug: Skolengo's API throws a 500 when filtering by
            # dueDate range if any assignment in scope has no due date set,
            # and both bounds of the filter are mandatory (so we can't just
            # drop one). The error detail isn't always present (sometimes
            # it's a bare INTERNAL_SERVER_ERROR with no message), so match
            # on any 500 from this endpoint rather than the specific
            # getDueDateTime message. Fall back to the homework assignments
            # already embedded in the agenda response, which isn't affected.
            _LOGGER.debug(
                "Homework endpoint returned a 500 (likely the Skolengo "
                "no-due-date server bug); falling back to agenda-embedded homework"
            )
            return self._get_homework_via_agenda(student_id, start, end, not_before)

    def _get_homework_via_agenda(
        self, student_id: str, start: date, end: date, not_before: date | None = None
    ) -> list[dict[str, Any]]:
        # homeworkAssignments are embedded under the agenda day they were
        # *assigned* on, not their due date, so an assignment given out
        # before `start` but due within [start, end] would otherwise be
        # missed. Query the agenda further back and filter by the
        # assignment's own dueDate to match what the primary endpoint would
        # have returned.
        agenda_start = start - timedelta(days=HOMEWORK_AGENDA_LOOKBACK_DAYS)
        if not_before is not None:
            # e.g. the start of the school year: nothing is assigned before it.
            agenda_start = max(agenda_start, not_before)
        days = self._get_agenda_paginated(
            student_id, agenda_start, end, "homeworkAssignments,homeworkAssignments.subject"
        )
        seen: set[str] = set()
        homework: list[dict[str, Any]] = []
        raw_count = 0
        for day in days:
            for hw in day.get("homeworkAssignments") or []:
                raw_count += 1
                hw_id = hw.get("id")
                if hw_id in seen:
                    continue
                due = (hw.get("dueDate") or hw.get("dueDateTime") or "")[:10]
                if due and not (start.isoformat() <= due <= end.isoformat()):
                    continue
                seen.add(hw_id)
                homework.append(hw)
        _LOGGER.debug(
            "Agenda fallback: %d day(s) from %s to %s, %d raw homework "
            "entries, %d kept after dueDate filter",
            len(days), agenda_start, end, raw_count, len(homework),
        )
        return homework

    def set_homework_done(self, homework_id: str, done: bool) -> None:
        url = f"{API_BASE_URL}/homework-assignments/{homework_id}"
        body = {
            "data": {
                "type": "homework",
                "id": homework_id,
                "attributes": {"done": done},
            }
        }
        if self.tokens and self.tokens.is_expired:
            self.refresh_access_token()
        try:
            resp = self._session.patch(
                url,
                json=body,
                headers={**self._headers(), "Content-Type": "application/json"},
                timeout=20,
            )
            resp.raise_for_status()
        except requests.RequestException as err:
            raise SkolengoApiError(f"Unable to update homework {homework_id}: {err}") from err

    def get_absences(self, student_id: str) -> list[dict[str, Any]]:
        """Fetch absence files, one `absenceType` at a time.

        Without a `filter[currentState.absenceType]`, Skolengo's server
        fails with a 500 (`Unrecognized field "totalResourceCount"` in its
        own counters deserialization), so the unfiltered call can't be
        used; querying each type separately works. A type that still
        fails is skipped so one bad type doesn't hide the others.
        """
        absences: list[dict[str, Any]] = []
        errors: list[SkolengoApiError] = []
        for absence_type in ABSENCE_TYPES:
            params = {
                "filter[student.id]": student_id,
                "filter[currentState.absenceType]": absence_type,
                "include": "currentState,currentState.absenceReason",
            }
            try:
                doc = self._request("GET", "/absence-files", params=params)
            except SkolengoApiError as err:
                errors.append(err)
                continue
            absences.extend(jsonapi_deserialize(doc) or [])
        if errors and len(errors) == len(ABSENCE_TYPES):
            raise errors[0]
        return absences

    def get_schooling_events(self, student_id: str) -> dict[str, Any]:
        """Observations and punishments (+ counters) of the "vie scolaire"
        screen. Not covered by the reference scolengo-api client: the path
        and relationships were read from the mobile app (Flutter) itself.
        """
        params = {
            "filter[student.id]": student_id,
            "include": (
                "observations,observations.reason,observations.issuer,"
                "punishments,punishments.reason,punishments.issuer,"
                "punishments.category,absences,latenesses"
            ),
        }
        doc = self._request("GET", "/schooling-events-wrappers", params=params)
        items = jsonapi_deserialize(doc) or []
        return items[0] if items else {}

    def get_school_news(self) -> list[dict[str, Any]]:
        """School-wide news ("actualités"); not tied to a student.

        The list never fills `attachments` (the server returns it empty);
        those only come from `get_school_news_item()`. The `illustration`
        (the article's picture) does come with the list.
        """
        params = {
            "include": "illustration,author,author.person,author.technicalUser",
            "page[limit]": 20,
        }
        doc = self._request("GET", "/schools-info", params=params)
        return jsonapi_deserialize(doc) or []

    def get_school_news_item_attachments(self, news_id: str) -> list[dict[str, Any]]:
        """Attachments of one news article (only available per article)."""
        doc = self._request("GET", f"/schools-info/{news_id}", params={"include": "attachments"})
        item = jsonapi_deserialize(doc) or {}
        return item.get("attachments") or []

    def download_file(self, url: str, max_bytes: int = MAX_DOWNLOAD_BYTES) -> tuple[bytes, str]:
        """Download a file (a news attachment/illustration) hosted on the
        school's ENT, authenticating with the API token like the mobile app.
        Returns (content, content type). Raises SkolengoApiError if the file
        is too large or the request fails.
        """
        if self.tokens and self.tokens.is_expired:
            self.refresh_access_token()
        headers = {"Authorization": f"Bearer {self.tokens.access_token}"} if self.tokens else {}
        try:
            with self._session.get(url, headers=headers, timeout=30, stream=True) as resp:
                resp.raise_for_status()
                declared = int(resp.headers.get("Content-Length") or 0)
                if declared > max_bytes:
                    raise SkolengoApiError(f"File too large ({declared} bytes)")
                content = bytearray()
                for chunk in resp.iter_content(64 * 1024):
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise SkolengoApiError("File too large")
                content_type = resp.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip()
        except requests.RequestException as err:
            raise SkolengoApiError(f"Unable to download file: {err}") from err
        return bytes(content), content_type

    def get_evaluations_settings(self, student_id: str) -> list[dict[str, Any]]:
        # `include=periods` is required to resolve the `periods` relationship
        # into full {id, label, startDate, endDate} objects -- without it,
        # only bare {type, id} linkage comes back (confirmed against the
        # reference scolengo-api client, since Skolengo's own docs don't
        # cover this).
        params = {"filter[student.id]": student_id, "include": "periods"}
        doc = self._request("GET", "/evaluations-settings", params=params)
        return jsonapi_deserialize(doc) or []

    def get_evaluations(self, student_id: str, period_id: str | None = None) -> list[dict[str, Any]]:
        """Best-effort: some schools return errors for this endpoint.

        Without an explicit `include`/`fields[...]`, Skolengo's JSON:API
        only returns bare {type, id} linkage for relationships and may
        omit attributes entirely -- notably `average`/`studentAverage`
        (the school's own officially-computed, coefficient-weighted
        subject average) on `evaluationService`, which is what we want to
        show rather than a naively-averaged mean of individual marks.
        """
        params: dict[str, Any] = {
            "filter[student.id]": student_id,
            "include": (
                "subject,teachers,evaluations,"
                "evaluations.evaluationResult,"
                "evaluations.evaluationResult.subSkillsEvaluationResults,"
                "evaluations.evaluationResult.subSkillsEvaluationResults.subSkill,"
                "evaluations.subSkills,evaluations.subSubject"
            ),
            "fields[evaluationService]": "coefficient,average,studentAverage,scale,subject,teachers",
            "fields[evaluation]": "title,topic,dateTime,coefficient,average,scale,evaluationResult,subSkills,subSubject",
            # Once any `fields[...]` is given, types without their own
            # entry come back without attributes -- so the marks and the
            # skill levels (which live on these) must be listed too.
            "fields[evaluationResult]": "mark,nonEvaluationReason,subSkillsEvaluationResults",
            "fields[subSkillEvaluationResult]": "level,subSkill",
            "fields[subSkill]": "shortLabel,label",
            # Some schools leave `title`/`topic` empty and the portal shows
            # the sub-subject (e.g. "participation 2") instead.
            "fields[subSubject]": "label",
        }
        if period_id:
            params["filter[period.id]"] = period_id
        try:
            try:
                doc = self._request("GET", "/evaluation-services", params=params)
            except SkolengoApiError as err:
                # The sub-subject part is a guess from the app's strings; if
                # the server rejects it, fall back to the known-good query.
                _LOGGER.debug("Evaluations with subSubject failed, retrying without: %s", err)
                params["include"] = params["include"].replace(",evaluations.subSubject", "")
                params["fields[evaluation]"] = params["fields[evaluation]"].replace(",subSubject", "")
                params.pop("fields[subSubject]")
                doc = self._request("GET", "/evaluation-services", params=params)
        except SkolengoApiError as err:
            _LOGGER.debug("Evaluations endpoint failed (non-fatal): %s", err)
            return []
        items = jsonapi_deserialize(doc) or []
        _LOGGER.debug("Raw evaluation-services payload: %s", items)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            self._debug_evaluation_detail(items, student_id)
        return items

    def _debug_evaluation_detail(
        self, evaluation_services: list[dict[str, Any]], student_id: str
    ) -> None:
        """Diagnostic (issue #21): log the raw detail of one untitled evaluation.

        Some schools return `title`/`topic` empty in the list endpoint while
        the portal shows a title. Fetch `/evaluations/<id>` once per session
        (debug logging only) to see whether the detail carries it.
        """
        if getattr(self, "_evaluation_detail_logged", False):
            return
        for service in evaluation_services:
            for evaluation in service.get("evaluations") or []:
                if evaluation.get("title") or evaluation.get("topic") or not evaluation.get("id"):
                    continue
                self._evaluation_detail_logged = True
                path = f"/evaluations/{evaluation['id']}"
                attrs = "title,topic,dateTime,coefficient,min,max,average,scale"
                flt = {"filter[student.id]": student_id}
                for label, params in (
                    ("fields only", {**flt, "fields[evaluation]": attrs}),
                    ("fields + service", {
                        **flt,
                        "include": "evaluationService",
                        "fields[evaluation]": attrs + ",evaluationService",
                    }),
                    ("fields + results", {
                        **flt,
                        "include": "evaluationResult,subSkills",
                        "fields[evaluation]": attrs + ",evaluationResult,subSkills",
                    }),
                    ("student filter only", flt),
                ):
                    try:
                        doc = self._request("GET", path, params=params)
                        _LOGGER.debug("Raw evaluation detail (%s) for %s: %s", label, path, doc)
                    except SkolengoApiError as err:
                        _LOGGER.debug("Evaluation detail (%s) for %s failed: %s", label, path, err)
                return
