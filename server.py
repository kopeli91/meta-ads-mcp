#!/usr/bin/env python3
"""meta-ads-mcp — read-only Meta (Facebook/Instagram) Marketing API MCP, stdio transport.

One file. Every call is a GET to the Graph API; nothing creates, edits, pauses or
deletes. The access token lives outside the repo (default ~/.meta-ads/meta_ads.env,
override with META_ADS_SECRETS_DIR).

Env (in meta_ads.env):
  META_ACCESS_TOKEN   system-user or long-lived user token with ads_read
  META_AD_ACCOUNT_ID  optional default account, digits or act_ prefix
  META_GRAPH_VERSION  optional, default below; Meta retires versions ~2 years after release
"""
import json
import os

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

SEC = os.path.expanduser(os.environ.get("META_ADS_SECRETS_DIR", "~/.meta-ads"))
ENV_FILE = f"{SEC}/meta_ads.env"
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


def _env():
    load_dotenv(ENV_FILE)
    token = os.environ.get("META_ACCESS_TOKEN")
    if not token:
        raise RuntimeError(
            f"No META_ACCESS_TOKEN in {ENV_FILE}. Create a system-user token with ads_read "
            "(see SETUP_PROMPT.md) and save it there as META_ACCESS_TOKEN=..."
        )
    version = os.environ.get("META_GRAPH_VERSION", "v23.0")
    return token, f"https://graph.facebook.com/{version}"


def _act(ad_account_id: str) -> str:
    acct = ad_account_id or os.environ.get("META_AD_ACCOUNT_ID", "")
    if not acct:
        raise RuntimeError("No ad_account_id given and META_AD_ACCOUNT_ID is not set. Run list_ad_accounts first.")
    return acct if acct.startswith("act_") else f"act_{acct}"


def _encode(params: dict) -> dict:
    return {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items() if v not in ("", None)}


def _get(path: str, params: dict | None = None, token: str | None = None) -> dict:
    default_token, base = _env()
    url = path if path.startswith("https://") else f"{base}/{path.lstrip('/')}"
    p = _encode(params or {}) if not path.startswith("https://") else {}
    p["access_token"] = token or default_token
    r = requests.get(url, params=p, timeout=120)
    if not r.ok:
        try:
            err = r.json().get("error", {})
            msg = f"{err.get('code')}/{err.get('error_subcode', '')}: {err.get('message')}"
        except ValueError:
            msg = r.text[:500]
        raise RuntimeError(f"GET {path.split('?')[0]} -> {r.status_code} {msg}")
    return r.json()


def _get_all(path: str, params: dict, limit: int, token: str | None = None) -> list:
    """Follow paging.next until `limit` rows or no more pages."""
    out, res = [], _get(path, params, token)
    for _ in range(MAX_PAGES):
        out.extend(res.get("data", []))
        nxt = res.get("paging", {}).get("next")
        if len(out) >= limit or not nxt:
            break
        res = _get(nxt, token=token)
    return out[:limit]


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
        raise ValueError("kind must be campaigns, adsets or ads")
    params = {"fields": fields or DEFAULT_FIELDS[kind], "limit": min(limit, 500)}
    filtering = []
    if effective_status:
        filtering.append({"field": "effective_status", "operator": "IN", "value": effective_status})
    if name_contains:
        filtering.append({"field": "name", "operator": "CONTAIN", "value": name_contains})
    if filtering:
        params["filtering"] = filtering
    return _get_all(f"{_act(ad_account_id)}/{kind}", params, limit)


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
        raise ValueError("level must be account, campaign, adset or ad")
    params = {
        "level": level,
        "fields": f"{LEVEL_NAME_FIELDS[level]},{fields or DEFAULT_INSIGHT_FIELDS},date_start,date_stop",
        "time_increment": time_increment,
        "breakdowns": breakdowns,
        "filtering": filtering or None,
        "limit": 500,
    }
    if since and until:
        params["time_range"] = {"since": since, "until": until}
    else:
        params["date_preset"] = date_preset
    node = object_id or _act(ad_account_id)
    return _get_all(f"{node}/insights", params, limit)


@mcp.tool()
def graph_get(path: str, fields: str = "", params: dict | None = None, as_page: str = "") -> dict:
    """Raw read of any Graph API node or edge, for what the tools above don't cover.
    path: e.g. "act_<id>/adcreatives", "act_<id>/customaudiences", "<ad_id>",
      "<ad_id>/previews?ad_format=DESKTOP_FEED_STANDARD". Organic: "<page_id>/published_posts",
      "<post_id>/insights", "<ig_user_id>/media", "<ig_media_id>/insights".
    fields: comma-separated, nested with braces: "creative{id,body}".
    params: extra query params (limit, filtering, breakdowns...); dict/list values are JSON-encoded.
    as_page: Facebook Page ID to call as. Needed for Page posts and Page/post insights
      (they reject non-page tokens with error #210). Not needed for Instagram."""
    if path.startswith("http"):
        raise ValueError("pass a Graph path, not a full URL")
    p = dict(params or {})
    if "?" in path:
        path, qs = path.split("?", 1)
        for pair in qs.split("&"):
            k, _, v = pair.partition("=")
            p.setdefault(k, v)
    if fields:
        p["fields"] = fields
    token = None
    if as_page:
        token = _get(as_page, {"fields": "access_token"}).get("access_token")
        if not token:
            raise RuntimeError(f"No page token for {as_page}; the token needs pages_read_engagement and Page access.")
    return _get(path, p, token)


if __name__ == "__main__":
    mcp.run()
