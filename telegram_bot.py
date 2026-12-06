import os
import re
import tempfile
import time

import requests

import main


CALLSIGN_PATTERN = re.compile(r"^[A-Z0-9]+(?:/[A-Z0-9]+)*$")


def _send(text: str, chat_id: int) -> None:
    main._send_telegram_text(
        text,
        bot_token=main.TELEGRAM_BOT_TOKEN,
        chat_id=str(chat_id),
        silent=main.TELEGRAM_SILENT,
    )


def handle_message(message: dict) -> None:
    chat = message.get("chat")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return
    chat_id = chat.get("id")
    if not isinstance(chat_id, int):
        return
    text = message.get("text")
    if not isinstance(text, str):
        _send("Send your amateur radio callsign to request a current DX report.", chat_id)
        return

    callsign = text.strip().upper()
    if callsign in {"/START", "/HELP"}:
        _send(
            "Send your amateur radio callsign for a one-time DX report. "
            "For automatic alerts, join your continent's channel.",
            chat_id,
        )
        return

    if (
        len(callsign) > 24
        or not CALLSIGN_PATTERN.fullmatch(callsign)
        or not any(c.isalpha() for c in callsign)
        or not any(c.isdigit() for c in callsign)
    ):
        _send("Callsign not recognized. Please send a valid amateur radio callsign.", chat_id)
        return
    continent = main.get_call_continent(callsign)
    coords = main.CONTINENT_REFERENCE_COORDS.get(continent) if continent else None
    if not continent or coords is None:
        _send("Could not determine your continent from this callsign.", chat_id)
        return

    try:
        spots = main.fetch_dxc_spots("DXReport")
    except requests.RequestException:
        _send("The DX feed is currently unavailable. Please try again later.", chat_id)
        return

    dxpeditions, source = main.load_dxpeditions()
    prop = None
    if main.get_propagation_summary is not None:
        try:
            prop = main.get_propagation_summary()
        except requests.RequestException:
            print("Warning: solar data could not be retrieved.")

    matches, _ = main._collect_new_matches(spots, dxpeditions, continent, {}, time.time())
    matches = [item for item in matches if main._should_send_telegram(item[1])]
    _send(
        f"Report for <code>{main._esc(callsign)}</code> ({continent}). "
        "Propagation uses an approximate continental reference, not your actual location."
        + ("\nDXpedition list unavailable; results may be incomplete." if source == "none" else ""),
        chat_id,
    )
    if not matches:
        _send("No matching DX spots are available right now, so no map can be generated.", chat_id)
        return
    main.send_telegram_alerts(
        matches,
        callsign,
        continent,
        bot_token=main.TELEGRAM_BOT_TOKEN,
        chat_id=str(chat_id),
        prop=prop,
        reference_coords=coords,
    )
    try:
        with tempfile.TemporaryDirectory(prefix="dx-report-") as directory:
            map_path = main._update_local_map(
                matches,
                continent,
                out_path=os.path.join(directory, "map.png"),
                reference_coords=coords,
            )
            if not map_path or main.send_photo_to_chats is None:
                _send("The map is unavailable; no destination could be mapped or map generation failed.", chat_id)
                return
            sent = main.send_photo_to_chats(
                image_path=map_path,
                caption=f"DX paths for <code>{main._esc(callsign)}</code> ({continent}); approximate continental reference.",
                bot_token=main.TELEGRAM_BOT_TOKEN,
                chat_ids=[str(chat_id)],
                silent=main.TELEGRAM_SILENT,
            )
            if not sent:
                _send("The map could not be sent. Please try again later.", chat_id)
    except OSError as err:
        print(f"Warning: map storage failed ({type(err).__name__}).")
        _send("The map could not be generated. Please try again later.", chat_id)


def run() -> None:
    if not main.TELEGRAM_BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is required.")

    offset = None
    url = f"https://api.telegram.org/bot{main.TELEGRAM_BOT_TOKEN}/getUpdates"
    while True:
        try:
            response = requests.post(
                url,
                json={"offset": offset, "timeout": 25, "allowed_updates": ["message"]},
                timeout=35,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("ok") is not True:
                print("Telegram getUpdates failed; retrying.")
                time.sleep(5)
                continue
            updates = payload.get("result")
            if not isinstance(updates, list):
                print("Telegram getUpdates returned an invalid response; retrying.")
                time.sleep(5)
                continue
        except (requests.RequestException, ValueError):
            print("Telegram getUpdates failed; retrying.")
            time.sleep(5)
            continue

        for update in updates:
            if not isinstance(update, dict) or not isinstance(update.get("update_id"), int):
                raise SystemExit("Telegram returned an invalid update; stopping to avoid losing it.")
            message = update.get("message")
            if isinstance(message, dict):
                try:
                    handle_message(message)
                except requests.RequestException:
                    print("Telegram response delivery failed.")
            offset = update["update_id"] + 1


if __name__ == "__main__":
    run()
