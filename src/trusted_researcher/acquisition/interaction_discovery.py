"""Discover forms and login flows without submitting or persisting field values."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Literal
from urllib.parse import urljoin, urlsplit

from lxml import etree, html

from .urls import normalize_url


@dataclass(frozen=True, slots=True)
class DiscoveredField:
    selector: str
    tag: str
    input_type: str
    name: str | None
    element_id: str | None
    autocomplete: str | None
    required: bool
    label: str | None
    secret_like: bool


@dataclass(frozen=True, slots=True)
class DiscoveredControl:
    selector: str
    control_type: str
    label: str


@dataclass(frozen=True, slots=True)
class DiscoveredForm:
    selector: str
    purpose: Literal["login", "search", "filter", "contact", "payment", "upload", "generic"]
    action_url: str
    method: str
    fields: tuple[DiscoveredField, ...]
    controls: tuple[DiscoveredControl, ...]
    risk_flags: tuple[str, ...]
    execution_policy: Literal["safe_read_only_candidate", "requires_owner_authorization"]
    suggested_steps: tuple[dict[str, str], ...]


def _xpath(tree: etree._ElementTree, element: etree._Element) -> str:
    return f"xpath={tree.getpath(element)}"


def _label(element: etree._Element, document: etree._Element) -> str | None:
    element_id = element.get("id")
    values: list[str] = []
    if element_id:
        values.extend(document.xpath("//label[@for=$target]//text()", target=element_id))
    for ancestor in element.iterancestors("label"):
        values.extend(ancestor.itertext())
        break
    for attribute in ("aria-label", "placeholder", "title"):
        if element.get(attribute):
            values.append(element.get(attribute, ""))
    text = " ".join(" ".join(values).split())
    return text[:300] or None


def _classify(fields: list[DiscoveredField], action: str, controls: list[DiscoveredControl]) -> str:
    corpus = " ".join(
        filter(
            None,
            [
                action,
                *(field.name for field in fields),
                *(field.element_id for field in fields),
                *(field.label for field in fields),
                *(control.label for control in controls),
            ],
        )
    ).casefold()
    types = {field.input_type for field in fields}
    if "password" in types or re.search(r"\b(login|log-in|signin|sign-in|登录|登陆)\b", corpus):
        return "login"
    if "file" in types:
        return "upload"
    if any(token in corpus for token in ("card", "payment", "checkout", "credit", "支付", "付款")):
        return "payment"
    if any(field.input_type == "search" for field in fields) or re.search(r"\b(search|query|keyword|搜索|检索)\b", corpus):
        return "search"
    if any(token in corpus for token in ("filter", "sort", "筛选", "过滤")):
        return "filter"
    if any(token in corpus for token in ("email", "message", "contact", "留言", "联系")):
        return "contact"
    return "generic"


def _risk_flags(fields: list[DiscoveredField], controls: list[DiscoveredControl], method: str) -> tuple[str, ...]:
    corpus = " ".join(
        filter(None, [*(field.name for field in fields), *(field.element_id for field in fields), *(field.label for field in fields), *(control.label for control in controls)])
    ).casefold()
    types = {field.input_type for field in fields}
    flags: set[str] = set()
    if "password" in types:
        flags.add("credential_entry")
    if "file" in types:
        flags.add("file_upload")
    if any(value in types for value in {"hidden"}) and method == "post":
        flags.add("state_changing_submission")
    if re.search(r"captcha|recaptcha|hcaptcha|验证码|人机", corpus):
        flags.add("captcha_or_human_verification")
    if re.search(r"otp|one.?time|verification.?code|2fa|mfa|短信码|动态码", corpus):
        flags.add("second_factor")
    if re.search(r"delete|remove|purchase|pay|checkout|submit order|删除|购买|支付", corpus):
        flags.add("destructive_or_financial_action")
    if method == "post":
        flags.add("post_submission")
    return tuple(sorted(flags))


def discover_interactions(raw_html: bytes | str, *, base_url: str) -> list[DiscoveredForm]:
    raw = raw_html.encode("utf-8") if isinstance(raw_html, str) else raw_html
    try:
        document = html.fromstring(raw)
    except (etree.ParserError, ValueError):
        return []
    tree = document.getroottree()
    forms = document.xpath("//form")
    # Login UIs sometimes omit a form and rely entirely on JavaScript.
    orphan_fields = document.xpath("//input[not(ancestor::form)]|//textarea[not(ancestor::form)]|//select[not(ancestor::form)]")
    roots: list[tuple[etree._Element | None, list[etree._Element]]] = [
        (form, form.xpath(".//input|.//textarea|.//select")) for form in forms
    ]
    if orphan_fields:
        roots.append((None, orphan_fields))
    output: list[DiscoveredForm] = []
    for root, elements in roots:
        fields: list[DiscoveredField] = []
        for element in elements:
            input_type = element.get("type", "text").casefold() if element.tag.casefold() == "input" else element.tag.casefold()
            name = element.get("name")
            element_id = element.get("id")
            label = _label(element, document)
            identity = " ".join(filter(None, (name, element_id, label, element.get("autocomplete")))).casefold()
            secret_like = input_type == "password" or bool(re.search(r"password|passwd|secret|token|otp|验证码|密码", identity))
            fields.append(
                DiscoveredField(
                    selector=_xpath(tree, element),
                    tag=element.tag.casefold(),
                    input_type=input_type,
                    name=name,
                    element_id=element_id,
                    autocomplete=element.get("autocomplete"),
                    required=element.get("required") is not None or element.get("aria-required", "").casefold() == "true",
                    label=label,
                    secret_like=secret_like,
                )
            )
        if not fields:
            continue
        control_elements = (
            root.xpath(".//button|.//input[@type='submit' or @type='button']")
            if root is not None
            else document.xpath("//button|//input[@type='submit' or @type='button']")
        )
        controls = [
            DiscoveredControl(
                selector=_xpath(tree, element),
                control_type=element.get("type", "button").casefold(),
                label=" ".join((element.get("value") or " ".join(element.itertext()) or element.get("aria-label") or "").split())[:300],
            )
            for element in control_elements
        ]
        action = urljoin(base_url, root.get("action", "") if root is not None else "")
        try:
            action_url = normalize_url(action)
        except ValueError:
            action_url = base_url
        method = (root.get("method", "get") if root is not None else "javascript").casefold()
        purpose = _classify(fields, action_url, controls)
        risks = _risk_flags(fields, controls, method)
        safe_read_only = purpose in {"search", "filter"} and method == "get" and not risks
        suggested: list[dict[str, str]] = []
        for field in fields:
            if field.input_type in {"hidden", "submit", "button", "checkbox", "radio"}:
                continue
            environment_name = re.sub(r"[^A-Z0-9]+", "_", (field.name or field.element_id or "FIELD").upper()).strip("_")
            suggested.append(
                {
                    "action": "fill_from_env",
                    "selector": field.selector,
                    "environment_variable": f"TR_FORM_{environment_name or 'FIELD'}",
                }
            )
        if controls:
            suggested.append({"action": "click", "selector": controls[0].selector})
        output.append(
            DiscoveredForm(
                selector=_xpath(tree, root) if root is not None else "javascript_orphan_fields",
                purpose=purpose,  # type: ignore[arg-type]
                action_url=action_url,
                method=method,
                fields=tuple(fields),
                controls=tuple(controls),
                risk_flags=risks,
                execution_policy="safe_read_only_candidate" if safe_read_only else "requires_owner_authorization",
                suggested_steps=tuple(suggested),
            )
        )
    # Discover the entry step for federated/login flows whose credential form
    # lives on a later page or an external identity provider.
    known_selectors = {form.selector for form in output}
    for element in document.xpath("//a[@href]|//button[not(ancestor::form)]"):
        label = " ".join(
            (
                " ".join(element.itertext())
                or element.get("aria-label")
                or element.get("title")
                or ""
            ).split()
        )
        identity = f"{label} {element.get('id', '')} {element.get('class', '')}".casefold()
        if not re.search(r"\b(login|log[ -]?in|signin|sign[ -]?in|sso|登录|登陆|统一认证)\b", identity):
            continue
        selector = _xpath(tree, element)
        if selector in known_selectors:
            continue
        href = element.get("href")
        target = urljoin(base_url, href) if href else base_url
        try:
            action_url = normalize_url(target)
        except ValueError:
            action_url = base_url
        base_host = (urlsplit(base_url).hostname or "").casefold()
        target_host = (urlsplit(action_url).hostname or "").casefold()
        risks = ["credential_flow_entry"]
        if target_host and target_host != base_host:
            risks.append("cross_domain_identity_redirect")
        output.append(
            DiscoveredForm(
                selector=selector,
                purpose="login",
                action_url=action_url,
                method="navigation" if href else "javascript",
                fields=(),
                controls=(DiscoveredControl(selector, "link" if href else "button", label[:300]),),
                risk_flags=tuple(sorted(risks)),
                execution_policy="requires_owner_authorization",
                suggested_steps=({"action": "click", "selector": selector},),
            )
        )
        known_selectors.add(selector)
    return output


def interaction_discovery_payload(forms: list[DiscoveredForm]) -> dict[str, object]:
    return {
        "form_count": len(forms),
        "login_form_count": sum(form.purpose == "login" for form in forms),
        "safe_read_only_candidate_count": sum(form.execution_policy == "safe_read_only_candidate" for form in forms),
        "forms": [asdict(form) for form in forms],
        "execution_policy": "discovery_only; submission requires an explicit owner-authorized browser rule",
        "field_values_persisted": False,
    }
