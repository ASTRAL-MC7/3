import os
import logging
import asyncio
from concurrent.futures import ThreadPoolExecutor

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from db import get_pool, init_db, save_person, get_name_by_face_token, delete_person
from face_api import (
    ensure_faceset_exists,
    enroll_face,
    search_face,
    extract_best_frame_as_jpeg,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]

# Admin(s) who receive the video whenever someone is recognized.
ADMIN_IDS = [5523761749]

# Face++ recommends a confidence cutoff based on desired false-accept
# rate. We use their "1e-5" threshold (very low false-accept chance).
# Falls back to 75 if Face++ doesn't return thresholds for some reason.
DEFAULT_CONFIDENCE_THRESHOLD = 75.0

# Video-frame extraction is lightweight, but keep it off the event loop.
executor = ThreadPoolExecutor(max_workers=2)

# Tracks who is mid-enrollment: {telegram_user_id: name}
pending_enroll = {}


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Hi! Send me a circle video (video note) and I'll check who you are.\n\n"
        "To register yourself first:\n"
        "1) Send /enroll YourName\n"
        "2) Then send one clear photo of your face."
    )


async def enroll(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /enroll YourName")
        return
    name = " ".join(context.args).strip()
    pending_enroll[update.message.from_user.id] = name
    await update.message.reply_text(f"Got it. Now send one clear photo of {name}'s face.")


async def remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /remove YourName")
        return
    name = " ".join(context.args).strip()
    pool = context.bot_data["pool"]
    await delete_person(pool, name)
    await update.message.reply_text(f"🗑️ Removed {name} from our records (if they existed).")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    if user_id not in pending_enroll:
        return  # not in enroll flow, ignore random photos

    name = pending_enroll.pop(user_id)
    photo_file = await update.message.photo[-1].get_file()
    photo_bytes = bytes(await photo_file.download_as_bytearray())

    try:
        face_token = await enroll_face(photo_bytes, name)
    except Exception as e:
        logger.error(f"Face++ enroll error: {e}")
        await update.message.reply_text("⚠️ Something went wrong talking to the face API. Try again.")
        return

    if face_token is None:
        await update.message.reply_text(
            "Couldn't detect a face in that photo. Send /enroll again and try a clearer photo."
        )
        return

    pool = context.bot_data["pool"]
    await save_person(pool, name, face_token)
    await update.message.reply_text(f"✅ {name} enrolled successfully!")


async def handle_video_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status_msg = await update.message.reply_text("🔍 Checking...")

    video_note = update.message.video_note
    file = await video_note.get_file()
    path = f"/tmp/{video_note.file_unique_id}.mp4"
    await file.download_to_drive(path)

    loop = asyncio.get_running_loop()
    frame_jpeg = await loop.run_in_executor(executor, extract_best_frame_as_jpeg, path)

    try:
        os.remove(path)
    except OSError:
        pass

    if frame_jpeg is None:
        await status_msg.edit_text("❌ Couldn't read that video. Try sending it again.")
        return

    try:
        candidates, thresholds = await search_face(frame_jpeg)
    except Exception as e:
        logger.error(f"Face++ search error: {e}")
        await status_msg.edit_text("⚠️ Something went wrong talking to the face API. Try again.")
        return

    if not candidates:
        await status_msg.edit_text("❌ No face detected. Try again with better lighting/angle.")
        return

    threshold = thresholds.get("1e-5", DEFAULT_CONFIDENCE_THRESHOLD)
    logger.info(f"Face++ search candidates: {candidates}, threshold={threshold}")

    pool = context.bot_data["pool"]

    # Walk candidates best-to-worst; skip any that clear the confidence
    # bar but have no matching row in our DB (orphaned/duplicate faces
    # from a past failed enrollment).
    name = None
    for face_token, confidence in candidates:
        if confidence < threshold:
            break  # results are sorted by confidence, so nothing further will match
        matched_name = await get_name_by_face_token(pool, face_token)
        if matched_name:
            name = matched_name
            break

    if not name:
        await status_msg.edit_text("❌ Face not recognized.")
        return

    await status_msg.edit_text(f"✅ Accepted, Welcome {name}!")

    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=f"✅ {name} just checked in.",
            )
            await context.bot.forward_message(
                chat_id=admin_id,
                from_chat_id=update.message.chat_id,
                message_id=update.message.message_id,
            )
        except Exception as e:
            logger.error(f"Failed to notify admin {admin_id}: {e}")


async def post_init(application):
    await ensure_faceset_exists()
    logger.info("Face++ FaceSet ready.")

    pool = await get_pool()
    await init_db(pool)
    application.bot_data["pool"] = pool
    logger.info("Database ready.")


def main():
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("enroll", enroll))
    app.add_handler(CommandHandler("remove", remove))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.VIDEO_NOTE, handle_video_note))

    port = int(os.environ.get("PORT", "10000"))
    external_url = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
    webhook_path = BOT_TOKEN
    webhook_url = f"{external_url}/{webhook_path}"

    logger.info(f"Bot starting (webhook mode) on port {port} -> {webhook_url}")
    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path=webhook_path,
        webhook_url=webhook_url,
    )


if __name__ == "__main__":
    main()
