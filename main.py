#!/usr/bin/env python3

import argparse
import signal
import sys
from datetime import datetime
from discord_api import DiscordAPI
import utils


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Wipe Discord messages")
    parser.add_argument(
        "-c", "--config",
        default="config.toml",
        help="Path to the config file (default: config.toml)",
    )
    return parser.parse_args(argv)


def process_guild(api: DiscordAPI, guild: dict, user_id: str, rules_mode: str = "preserve", rule_channels: set = None, min_id: str = None, max_id: str = None) -> bool:
    guild_id, guild_name = str(guild["id"]), guild.get("name", "Unknown")
    print(f"\n=== Searching {guild_name} (Desktop Client) ===")

    channels = api.get_channels(guild_id=guild_id)
    if not channels or not channels.ok:
        print("  Failed to get channels")
        return True

    channels = channels.json()
    rule_channels = rule_channels or set()
    channel_query = ""

    if rules_mode == "target":
        if rule_channels:
            target_ids = [c["id"] for c in channels if str(c["id"]) in rule_channels]
            if not target_ids:
                print("  No targeted channels found in this guild, skipping")
                return True
            channel_query = "&" + "&".join(f"channel_id={i}" for i in target_ids)
    else:  # preserve
        if rule_channels:
            target_ids = [c["id"] for c in channels if str(c["id"]) not in rule_channels]
            if not target_ids:
                print("  All channels in this guild are preserved, skipping")
                return True
            channel_query = "&" + "&".join(f"channel_id={i}" for i in target_ids)
    skipped = 0
    retries = 0
    max_retries = api.max_retries

    if api.shutdown.is_set():
        return False

    search = api.search_guild(guild_id=guild_id, user_id=user_id, channel_query=channel_query, offset=0, min_id=min_id, max_id=max_id)
    search_data = search.json() if search and search.ok else {}
    if not search or not search.ok or "total_results" not in search_data:
        print("  No messages found or search failed")
        return True

    # Pagination walks pages via max_id=<last message on page>, so each page's
    # total_results counts only messages at or before that cursor. Track
    # failures per page; never subtract a running total from a fresh page.
    while search and search_data.get("total_results", 0) > 0:
        if api.shutdown.is_set():
            return False
        for thread in search_data.get("threads", []):
            if thread.get("thread_metadata", {}).get("archived"):
                api.unarchive_thread(thread=thread, guild_id=guild_id)

        messages = search_data.get("messages", [])
        if not messages:
            retries += 1
            if retries >= max_retries:
                print(f"  No messages returned after {max_retries} retries, moving on")
                break
            print(f"  No messages in response but {search_data.get('total_results', 0)} reported, retrying ({retries}/{max_retries})...")
            if api.shutdown.wait(5):
                return False
            search = api.search_guild(guild_id=guild_id, user_id=user_id, channel_query=channel_query, offset=0, min_id=min_id, max_id=max_id)
            search_data = search.json() if search and search.ok else {}
            continue

        retries = 0
        page_skipped = 0
        print(f"  {search_data.get('total_results', 0)} message(s) left")

        for content in messages:
            if api.shutdown.is_set():
                return False
            msg = content[0]
            # Channel / Guild message deletion using Desktop Chrome client
            res = api.delete(msg["channel_id"], msg["id"], guild_id=guild_id, use_mobile=False)
            if api.shutdown.is_set():
                return False
            if res and res.ok:
                print(f"  Deleted: {msg['content'][:50] or '[embed]'}")
            else:
                if res and res.status_code == 401:
                    print(f"  Critical error 401 encountered. Aborting to protect account.")
                    return False
                page_skipped += 1
                skipped += 1
                print("  Skipping message due to error")
            if utils.sleep_jittered(api.sleep_delay, shutdown=api.shutdown):
                return False
        if messages:
            lastid = messages[-1][0]["id"]
            search = api.search_guild(guild_id=guild_id, user_id=user_id, channel_query=channel_query, offset=0, min_id=min_id, max_id=lastid)
            if not search or not search.ok:
                print("  Search failed, stopping")
                return skipped == 0
            search_data = search.json()
            # If every message on the page failed, the next page (max_id=lastid)
            # still starts at the same failed message; avoid an infinite loop.
            if page_skipped and search_data.get("total_results", 0) == page_skipped:
                print(f"  {page_skipped} message(s) could not be deleted; moving on")
                break
    if skipped:
        print(f"  {skipped} message(s) skipped due to errors; continuing")
    return True


def process_dm(api: DiscordAPI, user_id: str, rules_mode: str = "preserve", dm_rules: set = None, min_id: str = None, max_id: str = None) -> bool:
    dm_rules = dm_rules or set()
    print("\n=== Searching Direct Messages (Android Client) ===")
    dms = api.search_dm(user_id=user_id, min_id=min_id, max_id=max_id)
    if not dms or not dms.ok:
        if dms and dms.status_code == 401:
            print(f"Critical error 401 encountered in DM search. Aborting.")
            return False
        return True

    dms_data = dms.json()
    retries = 0
    max_retries = api.max_retries

    while dms and dms_data.get("tabs", {}).get("messages", {}).get("total_results", 0) > 0:
        if api.shutdown.is_set():
            return False
        messages = dms_data["tabs"]["messages"]["messages"]

        if not messages:
            retries += 1
            if retries >= max_retries:
                print(f"  No messages returned after {max_retries} retries, moving on")
                break
            print(f"  No messages returned but {dms_data['tabs']['messages']['total_results']} reported, retrying ({retries}/{max_retries})...")
            if api.shutdown.wait(5):
                return False
            dms = api.search_dm(user_id=user_id, min_id=min_id, max_id=max_id)
            if not dms or not dms.ok:
                return True
            dms_data = dms.json()
            continue

        retries = 0
        timestamp = None
        print(f"  {dms_data['tabs']['messages']['total_results']} message(s) left")

        for message in messages:
            if api.shutdown.is_set():
                return False
            msg = message[0]
            channel_id = str(msg.get("channel_id", ""))
            if rules_mode == "preserve" and channel_id in dm_rules:
                print(f"  Skipping preserved DM channel: {channel_id}")
                timestamp = msg["id"]
                continue
            if rules_mode == "target" and dm_rules and channel_id not in dm_rules:
                print(f"  Skipping untargeted DM channel: {channel_id}")
                timestamp = msg["id"]
                continue
            # DM message deletion using Android OkHttp3 client
            res = api.delete(msg["channel_id"], msg["id"], use_mobile=True)
            if api.shutdown.is_set():
                return False
            if res and res.ok:
                print(f"  Deleted DM message: {msg['content'][:50] or '[embed]'}")
            else:
                if res and res.status_code == 401:
                    print(f"  Critical error 401 encountered in DM delete. Aborting.")
                    return False
                timestamp = msg["id"]
                print("  Skipping message due to error")
            if utils.sleep_jittered(api.sleep_delay, shutdown=api.shutdown):
                return False
        if messages:
            dms = api.search_dm(user_id=user_id, timestamp=timestamp, max_id=messages[-1][0]["id"], min_id=min_id)
            if not dms or not dms.ok:
                return True
            dms_data = dms.json()
    return True



VALID_RANGE_MODES = ("none", "date", "msgid")
VALID_RULES_MODES = ("preserve", "target")


def _parse_date(value, where: str) -> float:
    """Normalize a date bound to a unix timestamp. Accepts ISO strings
    (including trailing 'Z') and TOML-parsed datetime objects."""
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    raise ValueError(f"{where}: not a valid ISO 8601 date: {value!r}")


def _parse_guild_filters(guilds, where: str) -> dict[str, set[str]]:
    """Build a guild_id -> channel_ids map, rejecting invalid or duplicate entries."""
    if not isinstance(guilds, list):
        raise ValueError(f"{where}: must be a list")
    guild_filters: dict[str, set[str]] = {}
    for guild_entry in guilds:
        if not isinstance(guild_entry, dict):
            raise ValueError(f"{where}: each entry must be a mapping")
        raw_id = guild_entry.get("id")
        gid = "" if raw_id is None else str(raw_id)
        if not gid:
            raise ValueError(f"{where}: entry missing 'id'")
        if gid in guild_filters:
            raise ValueError(
                f"{where}: duplicate guild ID {gid!r} — combine channels into one entry"
            )
        channels = guild_entry.get("channels")
        if channels is None:
            ch_set: set[str] = set()
        elif isinstance(channels, list):
            ch_set = set(str(c) for c in channels)
        else:
            raise ValueError(f"{where} (guild {gid!r}): 'channels' must be a list")
        guild_filters[gid] = ch_set
    return guild_filters


def validate_config(cfg: dict) -> None:
    """Validate the parsed config. Raises ValueError on any problem.

    Must be called before any network request or DiscordAPI construction:
    misconfiguration must never fall back to a destructive default.
    """
    if not isinstance(cfg, dict):
        raise ValueError("config: top level must be a mapping")

    token = cfg.get("token")
    if not token or not isinstance(token, str):
        raise ValueError("token: missing or empty — required")

    range_cfg = cfg.get("range")
    if range_cfg is not None:
        if not isinstance(range_cfg, dict):
            raise ValueError("range: must be a mapping")
        mode = range_cfg.get("mode", "none")
        if mode not in VALID_RANGE_MODES:
            raise ValueError(
                f"range.mode: unknown value {mode!r}. Valid options: {', '.join(VALID_RANGE_MODES)}"
            )

        if mode == "date":
            date_cfg = range_cfg.get("date")
            if not isinstance(date_cfg, dict) or not date_cfg:
                raise ValueError("range.mode is 'date' but no range.date bounds given (need 'after' and/or 'before')")
            after = date_cfg.get("after")
            before = date_cfg.get("before")
            if after is None and before is None:
                raise ValueError("range.mode is 'date' but no bounds given (need 'after' and/or 'before')")
            after_ts = _parse_date(after, "range.date.after") if after is not None else None
            before_ts = _parse_date(before, "range.date.before") if before is not None else None
            if after_ts is not None and before_ts is not None and after_ts >= before_ts:
                raise ValueError(f"range.date: after ({after}) must be earlier than before ({before})")
        elif mode == "msgid":
            msgid_cfg = range_cfg.get("msgid")
            if not isinstance(msgid_cfg, dict) or not msgid_cfg:
                raise ValueError("range.mode is 'msgid' but no range.msgid bounds given (need 'after' and/or 'before')")
            after = msgid_cfg.get("after")
            before = msgid_cfg.get("before")
            if after is None and before is None:
                raise ValueError("range.mode is 'msgid' but no bounds given (need 'after' and/or 'before')")
            for name in ("after", "before"):
                val = msgid_cfg.get(name)
                if val is None:
                    continue
                try:
                    int(str(val))
                except ValueError:
                    raise ValueError(f"range.msgid.{name}: not a valid message ID: {val!r}") from None

    rules = cfg.get("rules")
    if rules is not None:
        if not isinstance(rules, dict):
            raise ValueError("rules: must be a mapping")
        raw_mode = str(rules.get("mode", "preserve")).lower()
        if raw_mode not in VALID_RULES_MODES:
            raise ValueError(
                f"rules.mode: unknown value {raw_mode!r}. Valid options: {', '.join(VALID_RULES_MODES)}"
            )
        for section_name in VALID_RULES_MODES:
            section = rules.get(section_name)
            if section is None:
                continue
            if not isinstance(section, dict):
                raise ValueError(f"rules.{section_name}: must be a mapping")
            guilds = section.get("guilds")
            if guilds is not None:
                _parse_guild_filters(guilds, f"rules.{section_name}.guilds")


def _resolve_range(cfg: dict) -> tuple[str | None, str | None]:
    """Map configured range bounds to Discord snowflake (min_id, max_id)."""
    range_cfg = cfg.get("range") or {}
    range_mode = range_cfg.get("mode", "none")
    min_id = None
    max_id = None
    if range_mode == "date":
        date_range = range_cfg.get("date") or {}
        start_date = date_range.get("after")
        end_date = date_range.get("before")
        if start_date is not None:
            start_unix = int(_parse_date(start_date, "range.date.after"))
            min_id = str(utils.to_snowflake(start_unix))
        if end_date is not None:
            end_unix = int(_parse_date(end_date, "range.date.before"))
            max_id = str(utils.to_snowflake(end_unix))
    elif range_mode == "msgid":
        msgid_range = range_cfg.get("msgid") or {}
        after_id = msgid_range.get("after")
        before_id = msgid_range.get("before")
        if after_id is not None:
            min_id = str(after_id)
        if before_id is not None:
            max_id = str(before_id)
    return min_id, max_id


def _run(api: DiscordAPI, cfg: dict) -> int:
    # Start a Gateway connection to maintain a live session during the wipe.
    # This keeps the account appearing online (like a real client) and catches
    # any auth token refreshes Discord may issue mid-session.
    gw = api.create_gateway(compress="zlib-stream")

    gw.start()
    if not gw.ready.wait(timeout=30):
        if not gw._runner_thread.is_alive():
            print("Error: Gateway runner thread exited before becoming ready")
            return 1
        print("Warning: Gateway did not become ready in time, proceeding without it")

    try:
        if gw.user:
            user = gw.user
            print(f"Logged in as: {user.get('username', 'Unknown')}")
        else:
            resp = api.get_current_user()
            if not resp or not resp.ok:
                print("Failed to get user data")
                return 1
            user = resp.json()
            print(f"Logged in as: {user.get('username', 'Unknown')}")

        min_id, max_id = _resolve_range(cfg)
        range_cfg = cfg.get("range") or {}
        range_mode = range_cfg.get("mode", "none")
        if range_mode == "date":
            date_range = range_cfg.get("date") or {}
            start_date = date_range.get("after")
            end_date = date_range.get("before")
            if start_date is not None and end_date is not None:
                print(f"Searching for messages between {start_date} and {end_date}")
            elif start_date is not None:
                print(f"Searching for messages after {start_date}")
            elif end_date is not None:
                print(f"Searching for messages before {end_date}")
        elif range_mode == "msgid":
            if min_id is not None and max_id is not None:
                print(f"Searching for messages between msgid {min_id} and {max_id}")
            elif min_id is not None:
                print(f"Searching for messages after msgid {min_id}")
            elif max_id is not None:
                print(f"Searching for messages before msgid {max_id}")

        rules = cfg.get("rules", {})
        raw_mode = str(rules.get("mode", "preserve")).lower()
        # Support "preserve" (spares listed items) and "target" (only deletes listed items)
        rules_mode = "target" if raw_mode == "target" else "preserve"
        rule_section = rules.get(rules_mode) or {}

        guild_filters = _parse_guild_filters(
            rule_section.get("guilds") or [], f"rules.{rules_mode}.guilds"
        )

        dm_rules = set(str(d) for d in rule_section.get("dms", []))

        guilds = api.get_user_guilds()
        if not guilds or not guilds.ok:
            print("Failed to get guilds")
            return 1

        guilds = guilds.json()

        if rules_mode == "target":
            guilds = [g for g in guilds if str(g["id"]) in guild_filters]
        else:
            # Preserve mode: skip guilds where entire guild is preserved (empty channel list)
            guilds = [
                g for g in guilds
                if not (str(g["id"]) in guild_filters and len(guild_filters[str(g["id"])]) == 0)
            ]

        if rules_mode == "target" and "dms" not in rule_section:
            print("\n=== Skipping Direct Messages (not targeted) ===")
        elif rules_mode == "target" and not dm_rules:
            # target mode with an explicit empty dms list: target nothing, not everything
            print("\n=== Skipping Direct Messages (target mode with empty dms list) ===")
        else:
            if not process_dm(api, user["id"], rules_mode=rules_mode, dm_rules=dm_rules, min_id=min_id, max_id=max_id):
                if api.shutdown.is_set():
                    print("\nInterrupted — stopping.")
                    return 130
                print("DM processing halted due to critical error.")
                return 1

        for g in guilds:
            if api.shutdown.is_set():
                print("\nInterrupted — stopping.")
                return 130
            gid = str(g["id"])
            rule_channels = guild_filters.get(gid, set())
            if not process_guild(api, g, user["id"], rules_mode=rules_mode, rule_channels=rule_channels, min_id=min_id, max_id=max_id):
                if api.shutdown.is_set():
                    print("\nInterrupted — stopping.")
                    return 130
                print(f"Guild processing halted on {g.get('name', 'guild')} due to critical error.")
                return 1
        print(f"Guilds processed: {len(guilds)}")
        return 0
    finally:
        gw.stop()


def main(argv=None):
    if sys.version_info < (3, 11):
        print(f"Error: Python 3.11+ is required (you have {sys.version.split()[0]}).")
        return 1
    args = parse_args(argv)
    try:
        import tomllib
        with open(args.config, "rb") as f:
            cfg = tomllib.load(f) or {}

        validate_config(cfg)

        api = DiscordAPI(
            token=cfg.get("token", ""),
            sleep_delay=cfg.get("sleepDelay", 0.5),
            max_retries=cfg.get("maxRetries", 15),
            max_conn_retries=cfg.get("maxConnRetries", 5),
        )

        def _handle_sigint(signum, frame):
            if api.shutdown.is_set():
                # Second Ctrl+C: force exit immediately.
                print("\nForce exit.", flush=True)
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                raise KeyboardInterrupt
            print("\nCtrl+C received — finishing current request, then stopping. Press Ctrl+C again to force quit.", flush=True)
            api.shutdown.set()

        signal.signal(signal.SIGINT, _handle_sigint)

        try:
            return _run(api, cfg)
        finally:
            api.close()

    except KeyError as e:
        print(f"Missing required configuration key: {e}")
        return 1
    except ValueError as e:
        print(f"Invalid configuration: {e}")
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        print(f"Error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
