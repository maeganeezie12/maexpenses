import logging
import re
import uuid
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.ext import ContextTypes

import scheduled
import subcategories
import trips
import sheets
import yahoo_watcher
from analytics import (
    build_category_avg_table,
    build_category_total_table,
    build_last_purchases_table,
    build_summary,
    has_investment_this_month,
    render_category_spend_chart,
    render_history_chart,
    render_net_income_chart,
    render_spending_by_month,
)
from budget import build_no_budget_message, render_budget_chart, set_budget
from config import ALLOWED_USER_ID, CATEGORIES, EMAIL_TIMEOUT_SECONDS, OUT_SHEET_NAME
from integrity import run_daily_check
from llm import CurrencyError, convert_to_sgd, find_explicit_category, parse_fee_reply, parse_expense, parse_income
from salary_reminder import acknowledge_salary_transfer, salary_transfer_due
from utils import extract_date, today_local

logger = logging.getLogger(__name__)


def _authorized(update: Update) -> bool:
    if not ALLOWED_USER_ID:
        return True
    return update.effective_user and update.effective_user.id == ALLOWED_USER_ID


_CATEGORY_BUTTON_ORDER = ["FNB"] + [c for c in CATEGORIES if c != "FNB"]


def _category_keyboard(row: int):
    buttons = [InlineKeyboardButton(cat, callback_data=f"cat:{row}:{cat}") for cat in _CATEGORY_BUTTON_ORDER]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return InlineKeyboardMarkup(rows)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Send me an expense like `3.9 lunch` and I'll log it to the *out* sheet "
        "(the amount can also be an expression like `100/3 lunch` to split a bill — "
        "+, -, / all work, division always rounds up to 2dp).\n"
        "Add a sub category by naming it right after the category (e.g. `12 lunch FNB snacks`). It must already exist in "
        "column E of the out sheet (or be a main category); singular/plural forms are standardised.\n"
        "Send /income 1221 salary to log income to the *in* sheet.\n\n"
        "Commands:\n"
        "/income — log income, e.g. /income 1221 salary (a bare number with no description defaults to salary)\n"
        "/undo — remove the last entry you logged\n"
        "/day — vs yesterday, by category, + last 7 days trend by category\n"
        "/week — week to date vs same days last week, by category, + last 4 weeks trend by category\n"
        "/month — month to date vs same days last month, by category, + last 3 months trend by category\n"
        "/year — year-to-date vs same period last year, by category\n"
        "/spending — stacked bar chart of every category by month (this/last/next year or all time)\n"
        "/avgspend — table of total/transactions/average per category (week/month/year), + chart vs all-time average\n"
        "/catspend — pick a category and a period (week/month/year); bar chart of that category's spend, "
        "each bar labeled with $ and % of the period, plus total/transactions/average in the title\n"
        "/setbudget — pick a savings % (10/15/20); it stays in effect every month until you pick a new one. "
        "Salary is your last recorded salary income in the *in* sheet, allowance to parents carries over from last "
        "month's Allowance expense, and the rest of the categories follow last full year's spend split\n"
        "/budget — this month's budget used vs remaining (with % used), by category\n"
        "/last — pick a category; last 10 purchases logged in it (date, item, amount)\n"
        "/history — total spending by day/week/month (this/last/next year or all time)\n"
        "/net — net income by month, income minus expenses (this/last/next year or all time)\n"
        "/schedule — list/add/remove scheduled (recurring) expenses, e.g. /schedule add bft 3.5 FNB daily\n"
        "/trip — log trips and see each trip's Travel spend by sub category (this/last/next year or all time)\n"
        "/checksheet — check for missing dates, missing categories, or new automated rows\n"
        "/gsheet — get the link to the out sheet\n"
        "/whoami — show your Telegram user ID\n"
        "/help — show this message\n\n"
        "Every Monday you'll also get an automatic recap of the week just finished, "
        "on the 25th a reminder if no Investment-category expense has been logged that month, "
        "and from the 25th onward a daily reminder to transfer salary to DBS until you tap Done "
        "(it then stays quiet for the rest of the month).",
        parse_mode="Markdown",
    )


async def whoami_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your Telegram user ID: {update.effective_user.id}")


async def undo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    last = sheets.pop_last_entry()
    if not last:
        await update.message.reply_text("Nothing to undo.")
        return
    sheets.clear_row(last["sheet"], last["row"], last.get("has_sub", False))
    await update.message.reply_text(f"Removed the last entry from the *{last['sheet']}* sheet.", parse_mode="Markdown")


async def gsheet_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(sheets.get_sheet_url(OUT_SHEET_NAME))


async def income_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    text = " ".join(context.args).strip()
    if not text:
        await update.message.reply_text("Usage: /income 1221 salary")
        return

    today = today_local()
    parsed = await parse_income(text, today)
    entry_date = parsed["date"] or today
    sheets.append_income(entry_date, parsed["amount"], parsed["description"])
    await update.message.reply_text(
        f"Logged income: {entry_date.strftime('%d %b %Y')} | ${parsed['amount']:.2f} | {parsed['description']}"
    )


_SETBUDGET_PERCENTS = (10, 15, 20)


def _setbudget_keyboard():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{p}%", callback_data=f"setbudget:{p}") for p in _SETBUDGET_PERCENTS]]
    )


async def setbudget_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(
        "Set this month's savings % — pick one (it stays in effect until you pick a new one):",
        reply_markup=_setbudget_keyboard(),
    )


async def setbudget_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, pct_str = query.data.split(":", 1)
    save_pct = float(pct_str)

    today = today_local()
    state = set_budget(save_pct, today)
    if state is None:
        await query.message.reply_text(
            "No salary income found in the *in* sheet yet. Log it first, e.g. /income 3200 salary",
            parse_mode="Markdown",
        )
        return

    chart = render_budget_chart(today)
    if chart:
        await query.message.reply_photo(photo=chart)
    else:
        await query.message.reply_text(build_no_budget_message())


async def budget_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    chart = render_budget_chart(today_local())
    if chart:
        await update.message.reply_photo(photo=chart)
    else:
        await update.message.reply_text(build_no_budget_message())


def _email_category_keyboard(msg_id: str):
    buttons = [InlineKeyboardButton(cat, callback_data=f"emailcat:{msg_id}:{cat}") for cat in _CATEGORY_BUTTON_ORDER]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return InlineKeyboardMarkup(rows)


def _pending_email_txns(context: ContextTypes.DEFAULT_TYPE) -> dict:
    return context.bot_data.setdefault("pending_email_txns", {})


async def _create_pending_email_txn(context: ContextTypes.DEFAULT_TYPE, txn: dict):
    # A short synthetic id, not the email's own (Yahoo Message-ID headers run
    # far longer than Telegram's 64-byte callback_data limit allows).
    pending_id = uuid.uuid4().hex[:10]
    text = f"💸 New outgoing transaction detected!\n{txn['item']} | ${txn['amount']:.2f}\nPick a category (or type to correct the description):"
    message = await context.bot.send_message(
        chat_id=ALLOWED_USER_ID, text=text, reply_markup=_email_category_keyboard(pending_id)
    )
    job = context.job_queue.run_once(
        _email_timeout_job, EMAIL_TIMEOUT_SECONDS, data=pending_id, name=f"emailtimeout:{pending_id}"
    )
    _pending_email_txns(context)[pending_id] = {
        "item": txn["item"],
        "amount": txn["amount"],
        "date": txn["date"],
        "chat_id": message.chat_id,
        "tg_message_id": message.message_id,
        "timeout_job": job,
    }


async def _email_timeout_job(context: ContextTypes.DEFAULT_TYPE):
    msg_id = context.job.data
    pending = _pending_email_txns(context)
    txn = pending.pop(msg_id, None)
    if not txn:
        return  # already resolved by a button press or text override

    await context.bot.edit_message_text(
        chat_id=txn["chat_id"],
        message_id=txn["tg_message_id"],
        text=f"⏱️ New outgoing transaction detected!\n{txn['item']} | ${txn['amount']:.2f}\n\nTimed out — not logged.",
        reply_markup=None,
    )


async def email_poll_job(context: ContextTypes.DEFAULT_TYPE):
    if not ALLOWED_USER_ID:
        return

    try:
        alerts = yahoo_watcher.poll_alerts()
    except Exception:
        logger.exception("Yahoo Mail poll failed")
        return

    for event in alerts["paylah"]:
        if event["type"] == "outgoing":
            await _create_pending_email_txn(context, event)
        elif event["type"] == "unparsed":
            await context.bot.send_message(
                chat_id=ALLOWED_USER_ID,
                text=f"⚠️ Got a PayLah! alert email I couldn't parse — log it manually.\n{event['snippet']}",
            )

    for alert in alerts["paynow"]:
        await context.bot.send_message(
            chat_id=ALLOWED_USER_ID,
            text=f"💰 Received ${alert['amount']:.2f} via PayNow from {alert['sender']}",
        )


_FEE_CATEGORY = "Investment"


def _pending_fees(context: ContextTypes.DEFAULT_TYPE) -> dict:
    return context.bot_data.setdefault("pending_fees", {})


def _remember_logged_row(context: ContextTypes.DEFAULT_TYPE, row: int, entry_date, item: str):
    """Remember what was logged in a sheet row, so a later category change to
    Investment (via the Wrong category? buttons) can still ask about a fee."""
    rows = context.bot_data.setdefault("logged_rows", {})
    rows[row] = (entry_date, item)
    while len(rows) > 50:
        rows.pop(next(iter(rows)))


async def _ask_transaction_fee(context: ContextTypes.DEFAULT_TYPE, chat_id: int, entry_date, item: str):
    fee_id = uuid.uuid4().hex[:10]
    _pending_fees(context)[fee_id] = {"date": entry_date, "item": item}
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"Was there a transaction fee for {item}?\n"
            "Reply with the amount (e.g. 2.5, or 2.5 usd), or tap No fee."
        ),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("No fee", callback_data=f"fee:no:{fee_id}")]]),
    )


async def fee_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return
    _, _, fee_id = query.data.split(":", 2)
    if _pending_fees(context).pop(fee_id, None) is None:
        await query.answer("Already handled")
        return
    await query.answer("No fee")
    await query.edit_message_text(f"{query.message.text.splitlines()[0]}\nNo transaction fee.", reply_markup=None)


async def _handle_fee_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
    """If a fee question is open and `text` is just an amount (optionally with a
    currency), log it as a fee row and return True; otherwise return False."""
    pending = _pending_fees(context)
    if not pending:
        return False
    fee = parse_fee_reply(text)
    if not fee:
        return False

    fee_id, info = list(pending.items())[-1]
    amount, code = fee
    try:
        sgd = await convert_to_sgd(amount, code, info["date"])
    except CurrencyError as e:
        await update.message.reply_text(f"{e} — fee not logged. Try again shortly, or enter it in SGD.")
        return True

    pending.pop(fee_id, None)
    description = f"{info['item']} transaction fee"
    if code != "SGD":
        description += f" ({amount:,.2f} {code})"
    sheets.append_expense(info["date"], description, float(sgd), _FEE_CATEGORY)
    await update.message.reply_text(
        f"Logged expense: {info['date'].strftime('%d %b %Y')} | {description} | ${sgd:.2f} | {_FEE_CATEGORY}"
    )
    return True


async def email_category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    _, msg_id, category = query.data.split(":", 2)
    pending = _pending_email_txns(context)
    txn = pending.pop(msg_id, None)
    if not txn:
        await query.answer("Already handled")
        return

    if txn["timeout_job"]:
        txn["timeout_job"].schedule_removal()
    await query.answer(f"Logged as {category}")
    row = sheets.append_expense(txn["date"], txn["item"], txn["amount"], category)
    await query.edit_message_text(
        f"Logged expense: {txn['date'].strftime('%d %b %Y')} | {txn['item']} | ${txn['amount']:.2f} | {category}",
        reply_markup=None,
    )
    if category == _FEE_CATEGORY:
        await _ask_transaction_fee(context, query.message.chat_id, txn["date"], txn["item"])


async def _handle_email_override(update: Update, context: ContextTypes.DEFAULT_TYPE, msg_id: str, txn: dict, text: str):
    if txn["timeout_job"]:
        txn["timeout_job"].schedule_removal()
        txn["timeout_job"] = None
    txn["item"] = text
    explicit_category, sub, cleaned = subcategories.resolve(text)

    if explicit_category:
        _pending_email_txns(context).pop(msg_id, None)
        description = cleaned if sub else text
        sheets.append_expense(txn["date"], description, txn["amount"], explicit_category, sub)
        await update.message.reply_text(
            f"Logged expense: {txn['date'].strftime('%d %b %Y')} | {description} | ${txn['amount']:.2f} | "
            f"{explicit_category}" + (f" > {sub}" if sub else "")
        )
        if explicit_category == _FEE_CATEGORY:
            await _ask_transaction_fee(context, update.message.chat_id, txn["date"], description)
    else:
        # Stays pending with no active timeout — she's engaged now, no need to expire it on her.
        await update.message.reply_text(
            f'Got it — description set to "{text}". Pick a category:',
            reply_markup=_email_category_keyboard(msg_id),
        )


_VALUE_PATTERN = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?![\w]|-\w)")


def _has_value(text: str, today) -> bool:
    """True if the message carries an amount (a standalone number once any
    date phrase like '15/3' or 'ytd' is set aside), e.g. '12 lunch'."""
    text = re.sub(r"\bytd\b", "yesterday", text, flags=re.IGNORECASE)
    _, remaining = extract_date(text, today)
    return bool(_VALUE_PATTERN.search(remaining))


async def _close_pending_email_txn(context: ContextTypes.DEFAULT_TYPE, msg_id: str, txn: dict):
    _pending_email_txns(context).pop(msg_id, None)
    if txn["timeout_job"]:
        txn["timeout_job"].schedule_removal()
    try:
        await context.bot.edit_message_text(
            chat_id=txn["chat_id"],
            message_id=txn["tg_message_id"],
            text=f"💸 {txn['item']} | ${txn['amount']:.2f}\n\nSuperseded by your manual entry — not auto-logged.",
            reply_markup=None,
        )
    except Exception:
        logger.exception("Could not update superseded pending transaction message")


async def log_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    text = update.message.text.strip()
    today = today_local()

    if await _handle_fee_reply(update, context, text):
        return

    pending = _pending_email_txns(context)
    if pending:
        msg_id, txn = list(pending.items())[-1]  # most recently detected still-open one
        if not _has_value(text, today):
            await _handle_email_override(update, context, msg_id, txn, text)
            return
        # A message with an amount is a brand-new expense: close the pending one and log normally.
        await _close_pending_email_txn(context, msg_id, txn)

    try:
        parsed = await parse_expense(text, today)
    except CurrencyError as e:
        await update.message.reply_text(f"{e} — nothing logged. Try again shortly, or enter it in SGD.")
        return
    entry_date = parsed["date"] or today
    sub = parsed.get("sub_category")
    row = sheets.append_expense(entry_date, parsed["item"], parsed["price"], parsed["category"], sub)

    summary_line = (
        f"Logged expense: {entry_date.strftime('%d %b %Y')} | {parsed['item']} | "
        f"${parsed['price']:.2f} | {parsed['category']}" + (f" > {sub}" if sub else "")
    )
    if parsed.get("category_explicit"):
        await update.message.reply_text(summary_line)
    else:
        await update.message.reply_text(
            f"{summary_line}\nWrong category?", reply_markup=_category_keyboard(row)
        )
        _remember_logged_row(context, row, entry_date, parsed["item"])
    if parsed["category"] == _FEE_CATEGORY:
        await _ask_transaction_fee(context, update.message.chat_id, entry_date, parsed["item"])
        context.bot_data.get("logged_rows", {}).pop(row, None)


async def _send_summary(send_text, send_photo, send_media_group, pie_chart, trend_chart, caption):
    photos = [p for p in (pie_chart, trend_chart) if p]
    if len(photos) > 1:
        media = [InputMediaPhoto(photos[0], caption=caption)] + [InputMediaPhoto(p) for p in photos[1:]]
        await send_media_group(media=media)
    elif photos:
        await send_photo(photo=photos[0], caption=caption)
    else:
        await send_text(caption)


async def _summary(update: Update, kind: str):
    if not _authorized(update):
        return
    today = today_local()
    pie_chart, trend_chart, insights = build_summary(kind, today)
    await _send_summary(
        update.message.reply_text, update.message.reply_photo, update.message.reply_media_group,
        pie_chart, trend_chart, insights,
    )
    if kind == "y":
        await update.message.reply_text(build_category_total_table(kind, today), parse_mode="Markdown")


async def weekly_summary_job(context: ContextTypes.DEFAULT_TYPE):
    if not ALLOWED_USER_ID:
        return

    today = today_local()
    last_sunday = today - timedelta(days=(today.weekday() + 1) % 7)  # most recent Sunday on/before today
    pie_chart, trend_chart, insights = build_summary("w", last_sunday)

    async def send_text(text):
        await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=text)

    async def send_photo(photo, caption=None):
        await context.bot.send_photo(chat_id=ALLOWED_USER_ID, photo=photo, caption=caption)

    async def send_media_group(media):
        await context.bot.send_media_group(chat_id=ALLOWED_USER_ID, media=media)

    await _send_summary(send_text, send_photo, send_media_group, pie_chart, trend_chart, f"🗓️ Weekly recap\n\n{insights}")


async def summary_d_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _summary(update, "d")


async def summary_w_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _summary(update, "w")


async def summary_m_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _summary(update, "m")


async def summary_y_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _summary(update, "y")


def _year_option_keyboard(prefix: str, today, include_all: bool = True):
    """This Year / Last Year / Next Year / (All Time) — the standard order for
    every timeline-range picker in the bot."""
    buttons = [
        [InlineKeyboardButton(f"This Year ({today.year})", callback_data=f"{prefix}:this")],
        [InlineKeyboardButton(f"Last Year ({today.year - 1})", callback_data=f"{prefix}:last")],
        [InlineKeyboardButton(f"Next Year ({today.year + 1})", callback_data=f"{prefix}:next")],
    ]
    if include_all:
        buttons.append([InlineKeyboardButton("All Time", callback_data=f"{prefix}:all")])
    return InlineKeyboardMarkup(buttons)


async def spending_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(
        "Spending by category, by month — pick a range:", reply_markup=_year_option_keyboard("spend", today_local())
    )


async def spending_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, option = query.data.split(":", 1)
    chart = render_spending_by_month(option, today_local())
    if chart:
        await query.message.reply_photo(photo=chart)
    else:
        await query.message.reply_text("No expense data for that range.")


def _avg_period_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Week", callback_data="avgspend:w"),
                InlineKeyboardButton("Month", callback_data="avgspend:m"),
                InlineKeyboardButton("Year", callback_data="avgspend:y"),
            ]
        ]
    )


async def avgspend_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(
        "Average spend by category — pick a period:", reply_markup=_avg_period_keyboard()
    )


async def avgspend_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, kind = query.data.split(":", 1)
    today = today_local()
    table = build_category_avg_table(kind, today)
    await query.message.reply_text(table, parse_mode="Markdown")


def _catspend_category_keyboard():
    buttons = [InlineKeyboardButton(cat, callback_data=f"catspendcat:{cat}") for cat in _CATEGORY_BUTTON_ORDER]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return InlineKeyboardMarkup(rows)


def _catspend_period_keyboard(category: str):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Week", callback_data=f"catspendperiod:{category}:w"),
                InlineKeyboardButton("Month", callback_data=f"catspendperiod:{category}:m"),
                InlineKeyboardButton("Year", callback_data=f"catspendperiod:{category}:y"),
            ]
        ]
    )


async def catspend_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(
        "Category spend chart — pick a category:", reply_markup=_catspend_category_keyboard()
    )


async def catspend_category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, category = query.data.split(":", 1)
    await query.edit_message_text(
        f"Category: {category}. Now pick a period:", reply_markup=_catspend_period_keyboard(category)
    )


async def catspend_period_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, category, kind = query.data.split(":", 2)
    chart = render_category_spend_chart(category, kind, today_local())
    if chart:
        await query.message.reply_photo(photo=chart)
    else:
        await query.message.reply_text(f"No {category} expenses logged for that period.")


def _last_category_keyboard():
    buttons = [InlineKeyboardButton(cat, callback_data=f"lastcat:{cat}") for cat in _CATEGORY_BUTTON_ORDER]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return InlineKeyboardMarkup(rows)


async def last_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text("Last purchases — pick a category:", reply_markup=_last_category_keyboard())


async def last_category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, category = query.data.split(":", 1)
    table = build_last_purchases_table(category, today_local())
    await query.message.reply_text(table, parse_mode="Markdown")


def _history_granularity_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Day", callback_data="histgran:day"),
                InlineKeyboardButton("Week", callback_data="histgran:week"),
                InlineKeyboardButton("Month", callback_data="histgran:month"),
            ]
        ]
    )


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text("Total spending history — choose a granularity:", reply_markup=_history_granularity_keyboard())


async def history_granularity_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, granularity = query.data.split(":", 1)
    await query.edit_message_text(
        f"Granularity: {granularity}. Now pick a range:",
        reply_markup=_year_option_keyboard(f"histyear:{granularity}", today_local()),
    )


async def history_year_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, granularity, option = query.data.split(":", 2)
    chart = render_history_chart(granularity, option, today_local())
    if chart:
        await query.message.reply_photo(photo=chart)
    else:
        await query.message.reply_text("No expense data for that range.")


async def net_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(
        "Net income by month (income minus expenses) — pick a range:",
        reply_markup=_year_option_keyboard("net", today_local()),
    )


async def net_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    await query.answer()
    _, option = query.data.split(":", 1)
    chart = render_net_income_chart(option, today_local())
    if chart:
        await query.message.reply_photo(photo=chart)
    else:
        await query.message.reply_text("No income/expense data for that range.")


def _describe_row(values: list) -> str:
    return " | ".join(v for v in values if v) or "(no data)"


def _red_row_keyboard(sheet: str, row: int):
    return InlineKeyboardMarkup([[InlineKeyboardButton("Acknowledge", callback_data=f"redack:{sheet}:{row}")]])


def _salary_transfer_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Done", callback_data="salarydone")]])


async def _report_check_results(send_text):
    today = today_local()
    date_str = today.strftime("%d %b %Y")
    gap_rows, missing_category_rows, new_red_rows = run_daily_check()

    if gap_rows:
        lines = [f"Rows with a missing date ({date_str}) — fill these in before the bot reaches them:"]
        for g in gap_rows:
            lines.append(f"- {g['sheet']} row {g['row']}: {_describe_row(g['values'])}")
        await send_text("\n".join(lines))

    if missing_category_rows:
        lines = [f"Rows with a missing category ({date_str}):"]
        for m in missing_category_rows:
            lines.append(f"- {m['sheet']} row {m['row']}: {_describe_row(m['values'])}")
        await send_text("\n".join(lines))

    for r in new_red_rows:
        await send_text(
            f"New automated row detected ({date_str}) — {r['sheet']} row {r['row']}: {_describe_row(r['values'])}",
            reply_markup=_red_row_keyboard(r["sheet"], r["row"]),
        )

    investment_reminder_sent = False
    if today.day == 25 and not has_investment_this_month(today):
        await send_text(
            f"💰 {date_str}: no Investment-category expense has been logged this month — "
            "remember to invest to hit the multiplier!"
        )
        investment_reminder_sent = True

    salary_reminder_sent = False
    if salary_transfer_due(today):
        await send_text(
            f"🏦 {date_str}: remember to transfer this month's salary to DBS.",
            reply_markup=_salary_transfer_keyboard(),
        )
        salary_reminder_sent = True

    return gap_rows, missing_category_rows, new_red_rows, investment_reminder_sent, salary_reminder_sent


async def checksheet_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    async def send_text(text, reply_markup=None):
        await update.message.reply_text(text, reply_markup=reply_markup)

    gap_rows, missing_category_rows, new_red_rows, investment_reminder_sent, salary_reminder_sent = (
        await _report_check_results(send_text)
    )
    if not any((gap_rows, missing_category_rows, new_red_rows, investment_reminder_sent, salary_reminder_sent)):
        date_str = today_local().strftime("%d %b %Y")
        await update.message.reply_text(f"All clear ({date_str}) — no missing dates, missing categories, or new automated rows.")


async def daily_check_job(context: ContextTypes.DEFAULT_TYPE):
    if not ALLOWED_USER_ID:
        return

    async def send_text(text, reply_markup=None):
        await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=text, reply_markup=reply_markup)

    await _report_check_results(send_text)


_SCHEDULE_USAGE = (
    "Scheduled expenses (auto-logged to the out sheet):\n"
    "/schedule — list them (tap to remove)\n"
    "/schedule add <item> <amount> <category> [sub category] daily\n"
    "/schedule add <item> <amount> <category> weekly <mon..sun>\n"
    "/schedule add <item> <amount> <category> monthly <day 1-31>\n"
    "e.g. /schedule add bft 3.5 FNB daily"
)


def _schedule_list_keyboard(entries: list):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🗑 Remove #{e['id']} {e['item']}", callback_data=f"schedrm:{e['id']}")] for e in entries]
    )


def _parse_schedule_args(args: list):
    """['bft','3.5','fnb','daily'] -> (item, amount, category, freq, day) or an error string."""
    if len(args) < 4:
        return "Not enough arguments."
    freq_idx = next((i for i, a in enumerate(args) if a.lower() in ("daily", "weekly", "monthly")), None)
    if freq_idx is None or freq_idx < 3:
        return "Need: <item> <amount> <category> <daily|weekly|monthly> [day]."
    freq = args[freq_idx].lower()
    # "<category>" or "<category> <sub category>" right before the frequency word.
    cat_idx = freq_idx - 1
    sub = None
    if freq_idx >= 4 and subcategories.find_category(args[freq_idx - 2]) and subcategories.canonical_sub(args[freq_idx - 1]):
        cat_idx, sub = freq_idx - 2, subcategories.canonical_sub(args[freq_idx - 1])
    category = subcategories.find_category(args[cat_idx])
    if not category:
        return f"Unknown category '{args[cat_idx]}'. Choose from: {', '.join(CATEGORIES)}."
    try:
        amount = float(args[cat_idx - 1])
    except ValueError:
        return f"'{args[cat_idx - 1]}' is not a valid amount."
    item = " ".join(args[: cat_idx - 1]).strip()
    if not item:
        return "Missing item name."

    extra = args[freq_idx + 1 :]
    day = None
    if freq == "weekly":
        if not extra or extra[0].lower()[:3] not in scheduled.WEEKDAY_NAMES:
            return "Weekly needs a weekday, e.g. weekly mon."
        day = scheduled.WEEKDAY_NAMES.index(extra[0].lower()[:3])
    elif freq == "monthly":
        if not extra or not extra[0].isdigit() or not 1 <= int(extra[0]) <= 31:
            return "Monthly needs a day of month 1-31, e.g. monthly 15."
        day = int(extra[0])
    return item, amount, category, freq, day, sub


async def schedule_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    args = context.args or []
    if args and args[0].lower() == "add":
        parsed = _parse_schedule_args(args[1:])
        if isinstance(parsed, str):
            await update.message.reply_text(f"{parsed}\n\n{_SCHEDULE_USAGE}")
            return
        item, amount, category, freq, day, sub = parsed
        entry = scheduled.add_scheduled(item, amount, category, freq, day, today_local(), sub)
        await update.message.reply_text(f"Scheduled: {scheduled.describe(entry)}")
        return

    entries = scheduled.list_scheduled()
    if not entries:
        await update.message.reply_text(f"No scheduled expenses yet.\n\n{_SCHEDULE_USAGE}")
        return
    await update.message.reply_text(
        "Scheduled expenses:\n" + "\n".join(scheduled.describe(e) for e in entries) + "\n\nAdd more: /schedule add ...",
        reply_markup=_schedule_list_keyboard(entries),
    )


async def schedule_remove_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    removed = scheduled.remove_scheduled(int(query.data.split(":", 1)[1]))
    await query.answer("Removed" if removed else "Already removed")
    entries = scheduled.list_scheduled()
    if entries:
        await query.edit_message_text(
            "Scheduled expenses:\n" + "\n".join(scheduled.describe(e) for e in entries),
            reply_markup=_schedule_list_keyboard(entries),
        )
    else:
        await query.edit_message_text("No scheduled expenses.")


async def scheduled_expense_job(context: ContextTypes.DEFAULT_TYPE):
    for entry, d in scheduled.due_occurrences(today_local()):
        try:
            row = sheets.append_expense(
                d, entry["item"], entry["amount"], entry["category"], entry.get("sub_category")
            )
        except Exception:
            logger.exception("Failed to log scheduled expense #%s for %s", entry["id"], d)
            return  # keep order; retry on the next run
        scheduled.mark_logged(entry["id"], d)
        try:
            # Red text marks it as automated, so the daily check reports it
            # as a "new automated row" with an Acknowledge button.
            sheets.set_row_red(OUT_SHEET_NAME, row)
        except Exception:
            logger.exception("Logged scheduled expense #%s but failed to colour row %s red", entry["id"], row)


_TRIP_USAGE = (
    "Trips:\n"
    "/trip — trip breakdown for this/last/next year or all time\n"
    "/trip add <name> <start> to <end> — e.g. /trip add Japan 25 dec to 30 dec, or just /trip add Genting 14 mar for a day trip (no year = this year; also 5/3/2026 or 2026-03-05 work)\n"
    "/trip list — your trips (tap to remove)\n"
    "/trip remove <id> — remove a trip by its id\n\n"
    "Each trip sums your Travel-category expenses dated within its start–end dates, split by sub category."
)


def _trip_list_keyboard(items: list):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🗑 Remove #{t['id']} {t['name']}", callback_data=f"triprm:{t['id']}")] for t in items]
    )


async def trip_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    today = today_local()
    args = context.args or []

    if not args:
        await update.message.reply_text(
            "Trip breakdown — pick a range:", reply_markup=_year_option_keyboard("tripsum", today)
        )
        return

    if args[0].lower() == "add":
        parsed = trips.parse_trip_text(" ".join(args[1:]))
        if not parsed or not parsed[0]:
            await update.message.reply_text(
                f"Couldn't read that — I need a name and a date (or a start and end date, end not before start).\n\n{_TRIP_USAGE}"
            )
            return
        name, start, end = parsed
        trip = trips.add_trip(name, start, end)
        await update.message.reply_text(f"Trip added: {trips.describe(trip)}")
        return

    if args[0].lower() in ("remove", "rm", "delete"):
        raw = args[1].lstrip("#") if len(args) > 1 else ""
        if not raw.isdigit():
            await update.message.reply_text("Usage: /trip remove <id> — ids are shown in /trip list.")
            return
        removed = trips.remove_trip(int(raw))
        await update.message.reply_text(
            f"Removed trip: {trips.describe(removed)}" if removed else f"No trip with id #{raw}. Check /trip list."
        )
        return

    if args[0].lower() == "list":
        items = trips.list_trips()
        if not items:
            await update.message.reply_text("No trips logged yet.\n\n" + _TRIP_USAGE)
            return
        await update.message.reply_text(
            "Trips:\n" + "\n".join(trips.describe(t) for t in items), reply_markup=_trip_list_keyboard(items)
        )
        return

    await update.message.reply_text(_TRIP_USAGE)


async def trip_summary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return
    await query.answer()
    option = query.data.split(":", 1)[1]
    year = trips.year_for_option(option, today_local())
    chart, caption = trips.render_trip_chart(year)
    if chart:
        await query.message.reply_photo(photo=chart, caption=caption)
    else:
        await query.message.reply_text(caption)
    leftover = trips.unassigned_message(year)
    if leftover:
        await query.message.reply_text(leftover)


async def trip_remove_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return
    removed = trips.remove_trip(int(query.data.split(":", 1)[1]))
    await query.answer("Removed" if removed else "Already removed")
    items = trips.list_trips()
    if items:
        await query.edit_message_text(
            "Trips:\n" + "\n".join(trips.describe(t) for t in items), reply_markup=_trip_list_keyboard(items)
        )
    else:
        await query.edit_message_text("No trips logged.")


async def redack_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    _, sheet, row_str = query.data.split(":", 2)
    row = int(row_str)
    sheets.set_row_black(sheet, row)
    await query.answer("Marked as reviewed")
    await query.edit_message_text(f"{query.message.text}\n\n✅ Acknowledged", reply_markup=None)


async def salary_transfer_done_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    acknowledge_salary_transfer(today_local())
    await query.answer("Marked done — no more reminders this month")
    await query.edit_message_text(f"{query.message.text}\n\n✅ Done", reply_markup=None)


async def category_fix_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _authorized(update):
        await query.answer()
        return

    _, row_str, category = query.data.split(":", 2)
    sheets.update_category(int(row_str), category)
    await query.answer(f"Category set to {category}")

    lines = query.message.text.split("\n")
    lines[0] = re.sub(r"\|\s*[^|]+$", f"| {category}", lines[0])
    await query.edit_message_text(lines[0], reply_markup=None)

    logged = context.bot_data.get("logged_rows", {}).pop(int(row_str), None)
    if category == _FEE_CATEGORY and logged:
        await _ask_transaction_fee(context, query.message.chat_id, logged[0], logged[1])
