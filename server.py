#!/usr/bin/env python3
"""meta-ads-mcp — read-only Meta (Facebook/Instagram) Marketing API MCP, stdio transport.

One file. The access token lives outside the repo (default ~/.meta-ads/meta_ads.env,
override with META_ADS_SECRETS_DIR).

Read-only by construction, in layers:
  - every request is an HTTP GET to graph.facebook.com, nothing else;
  - paths, IDs, field lists and enum inputs are validated against allowlists, so a tool
    input can't smuggle in extra query parameters;
  - parameters that change what a GET does (method=, batch=, callback=, …) are refused;
  - the token goes in the Authorization header, never the URL, and network errors are
    reported without the URL, so the token can't end up in text returned to the model;
  - any `access_token` in an API response (e.g. Page tokens) is redacted before it is
    returned to the model.
Use a token with ads_read only, and the token itself can't write either.

Env (in meta_ads.env):
  META_ACCESS_TOKEN   system-user or long-lived user token with ads_read
  META_AD_ACCOUNT_ID  optional default account, digits or act_ prefix
  META_APP_SECRET     optional; if set, every call carries appsecret_proof (pair it with
                      "Require App Secret" in the app's advanced settings)
  META_GRAPH_VERSION  optional, default below; Meta retires versions ~2 years after release
"""
import hashlib
import hmac
import json
import os
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

SEC = os.path.expanduser(os.environ.get("META_ADS_SECRETS_DIR", "~/.meta-ads"))
ENV_FILE = f"{SEC}/meta_ads.env"
GRAPH_HOST = "graph.facebook.com"
MAX_PAGES = 50  # hard stop on paging loops

DEFAULT_FIELDS = {
    "campaigns": "id,name,status,effective_status,objective,daily_budget,lifetime_budget,"
                 "bid_strategy,buying_type,start_time,stop_time,created_time",
    "adsets": "id,name,status,effective_status,campaign_id,daily_budget,lifetime_budget,"
              "optimization_goal,billing_event,bid_strategy,bid_amount,start_time,end_time,targeting",
    "ads": "id,name,status,effective_status,campaign_id,adset_id,created_time,"
           "creative{id,name,title,body,object_type,thumbnail_url,effective_object_story_id}",
}
DEFAULT_INSIGHT_FIELDS = "spend,impressions,reach,frequency,clicks,cpc,cpm,ctr,actions,cost_per_action_type,purchase_roas"
LEVEL_NAME_FIELDS = {
    "account": "account_id,account_name",
    "campaign": "campaign_id,campaign_name",
    "adset": "campaign_name,adset_id,adset_name",
    "ad": "campaign_name,adset_name,ad_id,ad_name",
}
DATE_PRESETS = {"today", "yesterday", "last_3d", "last_7d", "last_14d", "last_28d", "last_30d",
                "last_90d", "this_week_mon_today", "this_week_sun_today", "last_week_mon_sun",
                "last_week_sun_sat", "this_month", "last_month", "this_quarter", "last_quarter",
                "this_year", "last_year", "maximum", "data_maximum"}
TIME_INCREMENTS = {"all_days", "monthly"} | {str(i) for i in range(1, 91)}

# Validation patterns
RE_ID = re.compile(r"\d+(_\d+)?")                       # object ids, incl. page-post ids "123_456"
RE_ACCOUNT = re.compile(r"(act_)?\d+")
RE_PATH = re.compile(r"[A-Za-z0-9_]+(/[A-Za-z0-9_]+){0,3}")  # node[/edge[/…]], no dots, no ?, no //
RE_FIELDS = re.compile(r"[A-Za-z0-9_.,{}()\s]*")          # Graph field syntax incl. nesting and .limit(n)
RE_LIST = re.compile(r"[A-Za-z0-9_,]*")                   # comma lists (breakdowns)
RE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
RE_STATUS = re.compile(r"[A-Z_]+")

# Query parameters that change what a GET does, or that only make sense for writes/auth.
BLOCKED_PARAMS = {"method", "_method", "access_token", "appsecret_proof", "batch", "callback",
                  "suppress_http_code", "redirect", "debug", "include_headers", "transport"}
# Paths that hand out or inspect credentials.
BLOCKED_ROOTS = {"oauth", "debug_token", "access_token", "dialog"}


class MetaError(RuntimeError):
    pass


# ---------- config ----------

def _env():
    load_dotenv(ENV_FILE)
    token = os.environ.get("META_ACCESS_TOKEN")
    if not token:
        raise MetaError(
            f"No META_ACCESS_TOKEN in {ENV_FILE}. Create a system-user token with ads_read "
            "(see SETUP_PROMPT.md) and save it there as META_ACCESS_TOKEN=..."
        )
    version = os.environ.get("META_GRAPH_VERSION", "v23.0")
    if not re.fullmatch(r"v\d+\.\d+", version):
        raise MetaError("META_GRAPH_VERSION must look like v23.0")
    return token, f"https://{GRAPH_HOST}/{version}"


# ---------- validation ----------

def _check(value: str, rx: re.Pattern, what: str) -> str:
    value = str(value).strip()
    if not rx.fullmatch(value):
        raise MetaError(f"Invalid {what}: {value[:60]!r}")
    return value


def _check_fields(fields: str) -> str:
    fields = _check(fields, RE_FIELDS, "fields")
    if "access_token" in fields.lower():
        raise MetaError("Requesting access_token fields is not allowed.")
    return fields


def _act(ad_account_id: str) -> str:
    acct = ad_account_id or os.environ.get("META_AD_ACCOUNT_ID", "")
    if not acct:
        raise MetaError("No ad_account_id given and META_AD_ACCOUNT_ID is not set. Run list_ad_accounts first.")
    acct = _check(acct, RE_ACCOUNT, "ad account id")
    return acct if acct.startswith("act_") else f"act_{acct}"


def _check_params(params: dict) -> dict:
    clean = {}
    for k, v in params.items():
        key = str(k).strip()
        if key.lower() in BLOCKED_PARAMS:
            raise MetaError(f"Parameter {key!r} is not allowed (read-only server).")
        if not re.fullmatch(r"[A-Za-z0-9_]+", key):
            raise MetaError(f"Invalid parameter name: {key[:40]!r}")
        if key.lower() == "fields":
            v = _check_fields(v)
        text = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
        # URLs are refused so a request can't point Meta's crawler somewhere. Filter values are
        # JSON inside one parameter and never fetched, so a URL there (e.g. a link filter) is fine.
        if "://" in text and key.lower() != "filtering":
            raise MetaError(f"URLs are not allowed in parameter {key!r}.")
        clean[key] = v
    return clean


# ---------- http ----------

def _redact(obj):
    """Remove any access token Meta returns (e.g. Page tokens from me/accounts) before the model sees it."""
    if isinstance(obj, dict):
        return {k: ("[redacted]" if k.lower() == "access_token" else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(x) for x in obj]
    return obj


def _encode(params: dict) -> dict:
    return {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items() if v not in ("", None)}


def _send(url: str, params: dict | None, token: str) -> dict:
    p = dict(params or {})
    secret = os.environ.get("META_APP_SECRET")
    if secret:
        p["appsecret_proof"] = hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()
    label = urlparse(url).path
    try:
        r = requests.get(url, params=p, headers={"Authorization": f"Bearer {token}"},
                         timeout=120, allow_redirects=False)
    except requests.RequestException as e:
        # The exception text contains the full URL; report only the type.
        raise MetaError(f"GET {label} failed: {type(e).__name__}") from None
    if not r.ok:
        try:
            err = r.json().get("error", {})
            msg = f"{err.get('code')}/{err.get('error_subcode', '')}: {err.get('message')}"
        except ValueError:
            msg = f"non-JSON response ({len(r.text)} bytes)"
        raise MetaError(f"GET {label} -> {r.status_code} {msg}")
    return r.json()


def _get(path: str, params: dict | None = None, token: str | None = None) -> dict:
    default_token, base = _env()
    path = _check(path, RE_PATH, "path")
    if path.split("/")[0].lower() in BLOCKED_ROOTS:
        raise MetaError("That path is not allowed (credential endpoint).")
    return _send(f"{base}/{path}", _encode(_check_params(params or {})), token or default_token)


def _get_next(next_url: str, token: str | None = None) -> dict:
    """Follow a paging.next URL from Graph: same host only, and with any token in it stripped."""
    default_token, _ = _env()
    u = urlparse(next_url)
    if u.scheme != "https" or u.netloc != GRAPH_HOST:
        raise MetaError("Refusing to follow a paging link to another host.")
    query = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
             if k.lower() not in ("access_token", "appsecret_proof")]
    if any(k.lower() in BLOCKED_PARAMS for k, _ in query):
        raise MetaError("Refusing a paging link with a blocked parameter.")
    return _send(urlunparse(u._replace(query=urlencode(query))), None, token or default_token)


def _get_all(path: str, params: dict, limit: int, token: str | None = None) -> list:
    """Follow paging.next until `limit` rows or no more pages."""
    out, res = [], _get(path, params, token)
    for _ in range(MAX_PAGES):
        out.extend(res.get("data", []))
        nxt = res.get("paging", {}).get("next")
        if len(out) >= limit or not nxt:
            break
        res = _get_next(nxt, token)
    return _redact(out[:limit])


# ---------- tools ----------

mcp = FastMCP("meta-ads")


@mcp.tool()
def list_ad_accounts() -> list:
    """Ad accounts the token can read (id, name, currency, timezone, status).
    The default account (META_AD_ACCOUNT_ID) is used by the other tools when ad_account_id is omitted."""
    return _get_all("me/adaccounts", {
        "fields": "id,account_id,name,currency,timezone_name,account_status,business{id,name}",
        "limit": 200,
    }, limit=1000)


@mcp.tool()
def list_entities(
    kind: str,
    ad_account_id: str = "",
    effective_status: list[str] | None = None,
    name_contains: str = "",
    fields: str = "",
    limit: int = 500,
) -> list:
    """List campaigns, adsets or ads with their settings (no metrics — use insights for that).
    kind: campaigns | adsets | ads. effective_status: e.g. ["ACTIVE"]; omit for all.
    name_contains: case-insensitive substring filter on name. fields: comma-separated Graph fields."""
    if kind not in DEFAULT_FIELDS:
        raise MetaError("kind must be campaigns, adsets or ads")
    params = {"fields": _check_fields(fields) if fields else DEFAULT_FIELDS[kind],
              "limit": max(1, min(int(limit), 500))}
    filtering = []
    if effective_status:
        statuses = [_check(str(s).upper(), RE_STATUS, "effective_status") for s in effective_status]
        filtering.append({"field": "effective_status", "operator": "IN", "value": statuses})
    if name_contains:
        filtering.append({"field": "name", "operator": "CONTAIN", "value": str(name_contains)[:200]})
    if filtering:
        params["filtering"] = filtering
    return _get_all(f"{_act(ad_account_id)}/{kind}", params, max(1, int(limit)))


@mcp.tool()
def insights(
    level: str = "campaign",
    ad_account_id: str = "",
    object_id: str = "",
    date_preset: str = "last_30d",
    since: str = "",
    until: str = "",
    time_increment: str = "all_days",
    fields: str = "",
    breakdowns: str = "",
    filtering: list[dict] | None = None,
    limit: int = 5000,
) -> list:
    """Performance metrics from the Marketing API /insights edge.
    level: account | campaign | adset | ad (one row per object per period).
    object_id: query one campaign/adset/ad instead of the whole account.
    date_preset: today, yesterday, last_7d, last_14d, last_30d, last_90d, this_month, last_month, maximum.
    since/until: YYYY-MM-DD, both inclusive; overrides date_preset when both are set.
    time_increment: all_days | 1 (daily) | 7 (weekly) | monthly.
    fields: comma-separated; default covers spend/impressions/reach/clicks/cpc/cpm/ctr/actions/roas.
    breakdowns: e.g. age, gender, country, region, publisher_platform, platform_position, device_platform.
    filtering: e.g. [{"field":"ad.name","operator":"CONTAIN","value":"spring"}]."""
    if level not in LEVEL_NAME_FIELDS:
        raise MetaError("level must be account, campaign, adset or ad")
    if str(time_increment) not in TIME_INCREMENTS:
        raise MetaError("time_increment must be all_days, monthly or a number of days (1-90)")
    params = {
        "level": level,
        "fields": f"{LEVEL_NAME_FIELDS[level]},{_check_fields(fields) if fields else DEFAULT_INSIGHT_FIELDS},date_start,date_stop",
        "time_increment": str(time_increment),
        "breakdowns": _check(breakdowns.replace(" ", ""), RE_LIST, "breakdowns") if breakdowns else "",
        "filtering": filtering or None,
        "limit": 500,
    }
    if since and until:
        params["time_range"] = {"since": _check(since, RE_DATE, "since"), "until": _check(until, RE_DATE, "until")}
    else:
        if date_preset not in DATE_PRESETS:
            raise MetaError(f"date_preset must be one of: {', '.join(sorted(DATE_PRESETS))}")
        params["date_preset"] = date_preset
    node = _check(object_id, RE_ID, "object_id") if object_id else _act(ad_account_id)
    return _get_all(f"{node}/insights", params, max(1, int(limit)))


@mcp.tool()
def graph_get(path: str, fields: str = "", params: dict | None = None, as_page: str = "") -> dict:
    """Raw read of a Graph API node or edge, for what the tools above don't cover.
    path: node or node/edge, letters/digits/underscores only, e.g. "act_<id>/adcreatives",
      "act_<id>/customaudiences", "<ad_id>", "<ad_id>/previews". Organic: "<page_id>/published_posts",
      "<post_id>/insights", "<ig_user_id>/media", "<ig_media_id>/insights".
      Put query options in params, not in the path (e.g. params={"ad_format": "DESKTOP_FEED_STANDARD"}).
    fields: comma-separated, nested with braces: "creative{id,body}".
    params: extra query params (limit, filtering, breakdowns…); dict/list values are JSON-encoded.
      Write-style params (method, batch, callback…) and URLs are refused.
    as_page: Facebook Page ID to call as. Needed for Page posts and Page/post insights
      (they reject non-page tokens with error #210). Not needed for Instagram.
    Any access_token in the response is redacted."""
    p = dict(params or {})
    if fields:
        p["fields"] = _check_fields(fields)
    token = None
    if as_page:
        page = _check(as_page, RE_ID, "as_page")
        default_token, base = _env()
        res = _send(f"{base}/{page}", {"fields": "access_token"}, default_token)
        token = res.get("access_token")
        if not token:
            raise MetaError(f"No page token for {page}; the token needs pages_read_engagement and Page access.")
    return _redact(_get(path, p, token))


if __name__ == "__main__":
    mcp.run()
