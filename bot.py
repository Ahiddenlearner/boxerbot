import requests
import os
import sqlite3
import json
import logging
import time
from datetime import datetime
from telegram import Update
from telegram.ext import (
    Application,
    ContextTypes,
    MessageHandler,
    filters,
    CommandHandler
)
from telegram.error import Forbidden
from keep_alive import keep_alive
# ===================== CONFIGURATION =====================
# Get token from environment variable
BOT_TOKEN = os.environ.get("BOT_TOKEN")  # ✅ GOOD!  # Get from @BotFather
MANDATORY_CHANNEL = "@NaNoProgrammers"  # Change this
API_URL = "https://api.eaes.et/api/v1/results/web"

# Rate Limiting Configuration
MAX_REQUESTS_PER_USER = 10
USER_COOLDOWN_SECONDS = 30  # Minimum time between requests from the same user
GLOBAL_RATE_LIMIT = 30  # Max requests per minute for the entire bot

# Database name (as requested)
DB_NAME = os.path.join(os.getcwd(), "resultss.db")
# =========================================================

# Enable logging
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# Global state for rate limiting
user_last_request = {}
request_timestamps = []

# --- DATABASE SETUP (Speed Optimized) ---
def setup_database():
    """Initialize the cache database with performance in mind."""
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    # WAL mode for better concurrency and speed
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    # Create table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS results (
            admission_no TEXT, 
            first_name TEXT,
            result_json TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (admission_no, first_name)
        )
    """)
    # Index for faster cache lookup
    cur.execute("CREATE INDEX IF NOT EXISTS idx_admission_name ON results (admission_no, first_name)")
    conn.commit()
    conn.close()
    logger.info("High-performance database setup complete")

# --- CORE API FUNCTION (With Caching) ---
def fetch_eaes_result(admission_no, first_name):
    """
    Fetches result from EAES API or returns cached version.
    Returns: dict with status, message, and data if successful
    """
    # Check cache first (SPEED)
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        SELECT result_json FROM results 
        WHERE admission_no = ? AND first_name = ?
        AND timestamp > datetime('now', '-6 hours')
    """, (admission_no, first_name))
    
    if cached := cur.fetchone():
        conn.close()
        logger.info(f"Cache hit for {admission_no}")
        return {
            "status": "success", 
            "data": json.loads(cached[0]), 
            "source": "cache"
        }
    
    # Call EAES API
    payload = {"admission_no": admission_no, "first_name": first_name}
    try:
        response = requests.get(API_URL, params=payload, timeout=10)
        
        if response.status_code == 200:
            result_data = response.json()
            # Save to cache
            cur.execute(
                "INSERT OR REPLACE INTO results (admission_no, first_name, result_json) VALUES (?, ?, ?)",
                (admission_no, first_name, json.dumps(result_data))
            )
            conn.commit()
            conn.close()
            
            logger.info(f"API success for {admission_no}")
            return {
                "status": "success", 
                "data": result_data, 
                "source": "api"
            }
            
        elif response.status_code == 404:
            conn.close()
            return {"status": "error", "message": "No result found for the provided Admission Number and First Name."}
        else:
            conn.close()
            return {"status": "error", "message": "The results server is experiencing issues. Please try again later."}
            
    except requests.exceptions.Timeout:
        conn.close()
        return {"status": "error", "message": "Request timeout. Please try again."}
    except requests.exceptions.RequestException:
        conn.close()
        return {"status": "error", "message": "Network error. Please try again."}
    finally:
        conn.close()

# --- RATE LIMITING CHECKS (SILENT) ---
def check_user_rate_limit(user_id):
    """Check if user is allowed to make a request. Returns True if allowed, False if silently limited."""
    global user_last_request
    
    now = time.time()
    last_request = user_last_request.get(user_id, 0)
    
    # Check cooldown
    if now - last_request < USER_COOLDOWN_SECONDS:
        logger.info(f"Silently rate-limiting user {user_id} (cooldown)")
        return False
        
    # Check global rate limit
    global request_timestamps
    current_minute = int(now / 60)
    # Remove timestamps older than 1 minute
    request_timestamps = [t for t in request_timestamps if t >= current_minute - 1]
    
    if len(request_timestamps) >= GLOBAL_RATE_LIMIT:
        logger.info(f"Silently rate-limiting user {user_id} (global limit)")
        return False
        
    # Update trackers
    user_last_request[user_id] = now
    request_timestamps.append(current_minute)
    return True

# --- CHANNEL MEMBERSHIP CHECK ---
async def is_user_member(user_id, context):
    """Check if user is a member of the mandatory channel."""
    try:
        member = await context.bot.get_chat_member(chat_id=MANDATORY_CHANNEL, user_id=user_id)
        return member.status in ['member', 'administrator', 'creator']
    except Forbidden:
        logger.error("Bot is not an admin in the mandatory channel!")
        return False
    except Exception as e:
        logger.error(f"Error checking channel membership: {e}")
        return False

# --- MESSAGE HANDLERS ---
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Main handler for all messages"""
    user_id = update.effective_user.id
    text = update.message.text.strip()
    
    # 1. SILENT RATE LIMITING CHECK
    if not check_user_rate_limit(user_id):
        return  # Silent exit - no response to user
    
    # 2. MANDATORY CHANNEL CHECK
    if not await is_user_member(user_id, context):
        await update.message.reply_text(
            f"Please join our channel first to use this bot:\n{MANDATORY_CHANNEL}\n\nAfter joining, send your Admission Number.",
            parse_mode='Markdown'
        )
        return
    
    # 3. CHECK IF MESSAGE IS 7-DIGIT ADMISSION NUMBER
    if text.isdigit() and len(text) == 7:
        context.user_data['admission_no'] = text
        await update.message.reply_text("First name:")
        return
        
    # 4. CHECK IF WE'RE EXPECTING A FIRST NAME
    if 'admission_no' in context.user_data:
        first_name = text
        admission_no = context.user_data['admission_no']
        
        # Send processing message
        processing_msg = await update.message.reply_text("⏳ Checking...")
        
        # Fetch results
        result = fetch_eaes_result(admission_no, first_name)
        
        if result["status"] == "success":
            data = result["data"]
            student_info = data.get('studentInfo', {})
            results = data.get('results', [])  # CORRECTED: This is the proper key name
             # Format response
            response_text = f"""
*✅ Result Found*

*Student Information:*
• Full Name: {student_info.get('FullName', 'N/A')}
• Admission No: {student_info.get('Admission_No', 'N/A')}
• School: {student_info.get('School', 'N/A')}

*Exam Results:*
"""
            # Add each subject result
            total_score = 0
            for i, subject_result in enumerate(results, 1):
                # Display all available fields for the subject
                subject_text = f"{i}. "
                for key, value in subject_result.items():
                    subject_text += f"{key}: {value} | "
                response_text += subject_text.rstrip(' | ') + "\n"
                
                # Try to calculate total score if possible
                if 'score' in subject_result and isinstance(subject_result['score'], (int, float)):
                    total_score += subject_result['score']
                elif 'marks' in subject_result and isinstance(subject_result['marks'], (int, float)):
                    total_score += subject_result['marks']
            
            # Add total score if calculated
            if total_score > 0:
                response_text += f"\n*Total Score: {total_score}*"
            
            await processing_msg.edit_text(response_text, parse_mode='Markdown')
            
        else:
            await processing_msg.edit_text(result["message"])
        
        # Clear the stored admission number for next conversation
        del context.user_data['admission_no']
        
    else:
        # If not admission number and not in conversation, prompt for admission number
        await update.message.reply_text("Send me your Admission Number:")

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start command"""
    await update.message.reply_text("Send me your Admission Number:")

# --- MAIN APPLICATION ---
def main():
    """Start the bot"""
    # Initialize database
    setup_database()
    keep_alive()   
    # Create application
    application = Application.builder().token(BOT_TOKEN).build()
    
    # Add handlers
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    application.add_handler(CommandHandler("start", start_command))
    
    # Start the bot
    print("🤖 Results Bot is running...")
    application.run_polling()

if __name__ == "__main__":
    main()
