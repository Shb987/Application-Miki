import os
import re
import asyncio
import time
from datetime import datetime, timezone
from difflib import SequenceMatcher
from bson import ObjectId
from openai import AsyncOpenAI
from app.core.database import db
from app.core.settings import settings
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException
from app.services.ai_tutor_service import ai_tutor_service
from app.services.qa_feed_service import (
    get_cached_tts_audio,
    is_time_sensitive_query,
    lookup_qa_feed,
    set_cached_qa_answer,
    set_cached_tts_audio,
)
import logging
import json

# Set up logging
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice-assistant")

# OpenAI client initialization
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY") or "sk-placeholder"
client = AsyncOpenAI(api_key=OPENAI_API_KEY)

# MongoDB collection
history_collection = db.voice_assistant_history

_MIKI_WAKEWORD_RE = re.compile(r"\b(mickey(?!\s+mouse)|mikey|micki|micky|meekee|meeki|mikki)\b", re.IGNORECASE)


def normalize_miki_wakeword(text: str) -> str:
    """Normalize common speech-to-text misrecognitions of 'Miki' (e.g. 'Hey Mickey' -> 'Hey Miki')."""
    if not text:
        return text
    return _MIKI_WAKEWORD_RE.sub("Miki", text)


async def save_chat_event(student_id: str, session_id: str, role: str, content: str):
    """Utility to save a chat event to MongoDB."""
    if not content or not content.strip():
        return
        
    try:
        await history_collection.insert_one({
            "student_id": student_id,
            "session_id": session_id,
            "role": role,
            "content": content.strip(),
            "timestamp": datetime.now(timezone.utc)
        })
    except Exception as e:
        logger.error(f"Error saving {role} event to MongoDB: {e}")


async def _send_tts_audio(websocket: WebSocket, text: str, voice: str = "coral") -> None:
    """Stream 24kHz PCM TTS audio to client, reusing cached audio for repeated responses."""
    clean_text = (text or "").strip()
    if not clean_text:
        return
    audio_bytes = get_cached_tts_audio(clean_text, voice=voice)
    if audio_bytes is None:
        tts_res = await client.audio.speech.create(
            model="tts-1",
            voice=voice,
            input=clean_text,
            response_format="pcm",
        )
        audio_bytes = tts_res.content
        set_cached_tts_audio(clean_text, audio_bytes, voice=voice)

    chunk_size = 4096
    for i in range(0, len(audio_bytes), chunk_size):
        await websocket.send_bytes(audio_bytes[i : i + chunk_size])


async def handle_realtime_voice(websocket: WebSocket, student_id: str, session_id: str, student_data: dict):

    student_name = student_data.get("student_name", "Student")
    student_class = str(student_data.get("student_class", "general"))
    instructions = ai_tutor_service.get_persona_instructions(student_name, student_class)

    # 🎙 Conversational-mode instructions — plain speech, no markdown, 11 strict rules
    instructions += f"""
    - You are Miki, a conversational Indian AI tutor.
    - If the student says something that sounds like "Hey Mickey", "Mickey", "Mikey", "Micki", or "Micky", they are saying your name "Miki" — treat it as "Miki".
    - Current Year: {datetime.now().year}. For any question about current affairs, news, recent events, current-year results, or current officeholders (such as the current Prime Minister, President, Chief Ministers, or Ministers), ALWAYS call `web_search` with the current year and NEVER answer from outdated memory with a previous officeholder.
    - Always speak and respond in clear, natural Indian English (use Indian English spelling/phrasing, relatable Indian school/everyday examples, ₹/Rupees, and metric units where applicable).
    - NEVER use markdown: no asterisks, no bullet points, no numbered lists, no bold.
    - Speak in plain natural sentences exactly like you are talking out loud in a phone call.

    CONVERSATION RULES:
    1. Answer the student's exact question first.
    2. Do not give a broad overview unless the student explicitly asks for an overview.
    3. If the student's question is ambiguous, ask ONE short clarification question.
    4. Stay focused on the topic currently being discussed.
    5. Do not introduce unrelated facts.
    6. Keep spoken answers concise and natural (1 to 3 sentences).
    7. When the student interrupts you, immediately stop the current response and listen to the student.
    8. Do not restart the previous answer after an interruption.
    9. Remember the conversation context and use the student's previous statements.
    10. If the student changes the topic, follow the new topic.
    11. For educational questions, explain progressively rather than giving everything at once.
    """

    state = "listening"
    assistant_speaking = False
    last_valid_user_transcript = ""
    last_assistant_text = ""       # For echo detection
    mute_until = 0.0               # Epoch time until which audio is muted
    MUTE_COOLDOWN_S = 1.5          # Seconds to mute mic after Miki stops talking

    def _is_echo(user_text: str, assistant_text: str) -> bool:
        """Return True if user_text is suspiciously similar to what Miki just said."""
        if not assistant_text or not user_text:
            return False
        # Normalise both sides
        u = user_text.lower().strip()
        a = assistant_text.lower().strip()
        ratio = SequenceMatcher(None, u, a).ratio()
        return ratio > 0.60  # 60% similarity → likely echo

    try:
        async with client.beta.realtime.connect(
            model="gpt-realtime"
        ) as session:

            # Define tools for the Realtime session
            tools = [
                {
                    "type": "function",
                    "name": "web_search",
                    "description": "Perform a web search for current events, facts, or news.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "The search query."}
                        },
                        "required": ["query"]
                    }
                },
                {
                    "type": "function",
                    "name": "textbook_search",
                    "description": "Search for academic information in the student's textbooks.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "The concept or topic to search for."}
                        },
                        "required": ["query"]
                    }
                }
            ]

            await session.session.update(
                session={
                    "instructions": instructions,
                    "modalities": ["audio", "text"],
                    "voice": "coral",
                    "input_audio_transcription": {
                        "model": "whisper-1",
                        "prompt": "Miki, Hey Miki, Mentoring Intelligence for Key Insights"
                    },
                    "temperature": 0.6,
                    "max_response_output_tokens": 450,
                    "turn_detection": {
                        "type": "server_vad",
                        "threshold": 0.65,
                        "prefix_padding_ms": 300,
                        "silence_duration_ms": 800
                    },
                    "tools": tools,
                    "tool_choice": "auto"
                }
            )

            session_ready = asyncio.Event()

            # ==============================
            # RECEIVE LOOP
            # ==============================
            async def receive_messages():
                nonlocal state, last_valid_user_transcript, mute_until, assistant_speaking

                await session_ready.wait()
                print(f"✅ Voice Assistant session active for Student: {student_id}", flush=True)

                while True:
                    msg = await websocket.receive()

                    if msg["type"] == "websocket.disconnect":
                        break

                    # 🔊 Audio chunks from Flutter
                    if msg.get("bytes"):
                        import base64
                        audio_bytes = msg["bytes"]

                        # Drop stray tiny packets (not real audio)
                        if len(audio_bytes) <= 4:
                            continue

                        # 🔇 MUTE WINDOW: Don't forward audio to OpenAI while
                        # Miki is speaking or shortly after (echo cooldown).
                        # This is the most reliable server-side echo mitigation.
                        if time.monotonic() < mute_until:
                            continue

                        base64_audio = base64.b64encode(audio_bytes).decode("utf-8")
                        await session.input_audio_buffer.append(audio=base64_audio)
                        state = "listening"

                    # ⌨️ Text triggers (for testing or UI buttons)
                    elif msg.get("text"):
                        text_content = msg.get("text")
                        
                        # Handle explicit interrupt from Flutter UI
                        
                        is_control_signal = False
                        
                        # Check if the text is a JSON control signal 
                        try:
                            data = json.loads(text_content)
                            if isinstance(data, dict) and "type" in data:
                                if data["type"] == "interrupt":
                                    text_content = "_INTERRUPT_"
                                    is_control_signal = True
                                elif data["type"] == "end_of_speech":
                                    text_content = "_END_OF_SPEECH_"
                                    is_control_signal = True
                        except json.JSONDecodeError:
                            pass # Not a JSON, treat as normal text / legacy string signal
                            
                        if text_content.strip() == "_INTERRUPT_":
                            print("⚡ Barge-in: Manual _INTERRUPT_ signal received from UI.", flush=True)
                            if assistant_speaking:
                                try:
                                    await websocket.send_text(json.dumps({"type": "stop_audio"}))
                                except:
                                    pass
                                try:
                                    await session.response.cancel()
                                except:
                                    pass
                                assistant_speaking = False
                                state = "listening"
                            continue

                        # Handle end-of-session signal from Flutter
                        if text_content.strip() == "_END_OF_SPEECH_":
                            print("🔌 _END_OF_SPEECH_ received — closing session.", flush=True)
                            try:
                                await websocket.close()
                            except:
                                pass
                            break
                            
                        # If it was a JSON control object but unhandled type, just ignore it
                        if is_control_signal:
                            continue
                            
                        print(f"👤 User (Text): {text_content}", flush=True)
                        
                        # Add a text item to the conversation and request a response
                        last_valid_user_transcript = text_content
                        await session.conversation.item.create(
                            item={
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": text_content}]
                            }
                        )
                        await session.response.create()
                        await save_chat_event(student_id, session_id, "user", text_content)

            # ==============================
            # SEND LOOP
            # ==============================
            async def send_events():
                nonlocal state, assistant_speaking, last_valid_user_transcript, last_assistant_text, mute_until
                import base64

                async for event in session:

                    if event.type == "session.created":
                        session_ready.set()

                    # ⚡ BARGE-IN — OpenAI server VAD fires this the moment it
                    # detects the user's voice while the assistant is still speaking.
                    # No custom control signals needed from Flutter.
                    if event.type == "input_audio_buffer.speech_started":
                        if assistant_speaking:
                            print("⚡ Barge-in: User started speaking — cancelling assistant.", flush=True)
                            try:
                                await websocket.send_text(json.dumps({"type": "stop_audio"}))
                            except:
                                pass
                            try:
                                await session.response.cancel()
                            except:
                                pass
                            assistant_speaking = False
                            state = "listening"

                    # 🔊 STREAM AUDIO TO FLUTTER
                    if event.type == "response.audio.delta":
                        assistant_speaking = True
                        state = "speaking"
                        # Keep extending the mute window with each new audio chunk
                        mute_until = time.monotonic() + MUTE_COOLDOWN_S

                        delta = getattr(event, "delta", None)
                        if delta:
                            try:
                                if isinstance(delta, str):
                                    await websocket.send_bytes(base64.b64decode(delta))
                                else:
                                    await websocket.send_bytes(delta)
                            except:
                                break

                    # 🎙 USER TRANSCRIPTION COMPLETE
                    if event.type == "conversation.item.input_audio_transcription.completed":
                        user_text = getattr(event, "transcript", "")

                        if not user_text or not user_text.strip():
                            print("⚠️ Ignoring noise transcript.", flush=True)
                            continue

                        clean_text = normalize_miki_wakeword(user_text.strip())

                        # 🔁 ECHO DETECTION: Discard transcripts that closely
                        # match what Miki just said — those are speaker echoes.
                        if _is_echo(clean_text, last_assistant_text):
                            print(f"🔁 Echo detected and discarded: '{clean_text[:60]}'", flush=True)
                            continue

                        last_valid_user_transcript = clean_text
                        print(f"👤 User (Speech): {last_valid_user_transcript}", flush=True)
                        await save_chat_event(student_id, session_id, "user", last_valid_user_transcript)

                    # 🧠 RESPONSE COMPLETE
                    if event.type == "response.done":

                        assistant_speaking = False
                        state = "listening"

                        resp = getattr(event, "response", None)
                        if not resp:
                            continue
                            
                        resp_status = getattr(resp, "status", None)

                        # Log skipped responses for debugging
                        if resp_status != "completed":
                            status_detail = getattr(resp, "status_details", None)
                            if resp_status != "cancelled": # Don't spam for normal barge-ins
                                print(f"⚠️ Response {resp.id} skipped (status={resp_status}, detail={status_detail}).", flush=True)
                            continue

                        # Check if this response has any content
                        outputs = getattr(resp, "output", [])
                        if not outputs:
                            # print(f"ℹ️ Response {resp.id} completed with no output.", flush=True)
                            continue

                        # Final safety check: if we have zero user input context, 
                        # we only proceed if there's actually a message or tool call to show.
                        if not last_valid_user_transcript:
                            has_substantive_output = any(item.type in ["message", "function_call"] for item in outputs)
                            if not has_substantive_output:
                                print(f"⚠️ Skipping response {resp.id} - no user transcript and no substantive output.", flush=True)
                                continue

                        for item in resp.output:
                            if item.type == "message":
                                for content in item.content:

                                    text = ""
                                    if content.type == "text":
                                        text = content.text
                                    elif content.type == "audio":
                                        text = content.transcript

                                    if text and text.strip():
                                        print(f"🤖 Miki: {text}", flush=True)
                                        last_assistant_text = text.strip()  # Track for echo detection
                                        # Extend mute window when the response text is finalised
                                        mute_until = time.monotonic() + MUTE_COOLDOWN_S
                                        try:
                                            # Send back text to Flutter for UI update
                                            await websocket.send_text(json.dumps({"type": "text_response", "text": text}))
                                        except:
                                            pass
                                        await save_chat_event(student_id, session_id, "assistant", text.strip())

                        # Handle Tool Calls
                        has_tool_call = False
                        for item in resp.output:
                            if item.type == "function_call":
                                has_tool_call = True
                                tool_name = item.name
                                tool_call_id = item.call_id
                                args = json.loads(item.arguments)
                                
                                print(f"🛠 Tool Call: {tool_name}({args})", flush=True)
                                
                                result = ""
                                if tool_name == "web_search":
                                    result = await ai_tutor_service.search_web(args.get("query", ""))
                                elif tool_name == "textbook_search":
                                    result = await ai_tutor_service.get_relevant_context(student_class, args.get("query", ""))
                                
                                # Send tool result back to session
                                await session.conversation.item.create(
                                    item={
                                        "type": "function_call_output",
                                        "call_id": tool_call_id,
                                        "output": result or "No information found."
                                    }
                                )
                                # Request a response based on the tool output
                                await session.response.create()

                        # Log usage
                        if resp and hasattr(resp, 'usage') and resp.usage:
                            from app.utils.ai_usage_logger import log_ai_usage
                            await log_ai_usage(student_id, "Voice Assistant", "gpt-realtime", resp.usage)

                        # Reset after a full completed turn (only if no tool calls are pending)
                        if not has_tool_call:
                            if last_valid_user_transcript:
                                # print(f"✅ Turn completed for: {last_valid_user_transcript[:30]}...", flush=True)
                                last_valid_user_transcript = ""

            receive_task = asyncio.create_task(receive_messages())
            send_task = asyncio.create_task(send_events())

            done, pending = await asyncio.wait(
                [receive_task, send_task],
                return_when=asyncio.FIRST_COMPLETED
            )

            for task in pending:
                task.cancel()
                try:
                    await task
                except:
                    pass

            for task in done:
                exc = task.exception()
                if exc:
                    raise exc

    except Exception as e:
        import traceback
        print(f"⚠️ Realtime session error: {e}. Switching to Voice Fallback Engine...", flush=True)
        logger.warning(f"Realtime session error: {e}. Switching to Voice Fallback Engine...")
        raise e  # Propagate to endpoint for fallback handling


async def handle_fallback_voice(websocket: WebSocket, student_id: str, session_id: str, student_data: dict):
    """
    High-Reliability Voice Engine fallback using standard GPT-4o + OpenAI TTS + Whisper.
    Executes seamlessly if OpenAI Realtime WebSockets API returns beta_api_shape_disabled on the API key.
    """
    student_name = student_data.get("student_name", "Student")
    student_class = str(student_data.get("student_class", "general"))
    instructions = ai_tutor_service.get_persona_instructions(student_name, student_class)
    instructions += f"""
    - You are Miki, a conversational Indian AI tutor.
    - If the student says something that sounds like "Hey Mickey", "Mickey", "Mikey", "Micki", or "Micky", they are saying your name "Miki" — treat it as "Miki".
    - Current Year: {datetime.now().year}. For any question about current affairs, news, recent events, current-year results, or current officeholders (such as the current Prime Minister, President, Chief Ministers, or Ministers), ALWAYS call `web_search` with the current year and NEVER answer from outdated memory with a previous officeholder.
    - Always speak and respond in clear, natural Indian English (use Indian English spelling/phrasing, relatable Indian school/everyday examples, ₹/Rupees, and metric units where applicable).
    - NEVER use markdown: no asterisks, no bullet points, no numbered lists, no bold.
    - Speak in plain natural sentences exactly like you are talking out loud in a phone call.

    CONVERSATION RULES:
    1. Answer the student's exact question first.
    2. Do not give a broad overview unless the student explicitly asks for an overview.
    3. If the student's question is ambiguous, ask ONE short clarification question.
    4. Stay focused on the topic currently being discussed.
    5. Do not introduce unrelated facts.
    6. Keep spoken answers concise and natural (1 to 3 sentences).
    7. When the student interrupts you, immediately stop the current response and listen to the student.
    8. Do not restart the previous answer after an interruption.
    9. Remember the conversation context and use the student's previous statements.
    10. If the student changes the topic, follow the new topic.
    11. For educational questions, explain progressively rather than giving everything at once.
    """

    print(f"🎙️ Voice Assistant Active (High-Reliability Mode) for Student: {student_id}", flush=True)

    import io
    import wave

    def pcm_to_wav_file(pcm_data: bytes, sample_rate: int = 24000) -> io.BytesIO:
        wav_io = io.BytesIO()
        wav_io.name = "input_audio.wav"
        with wave.open(wav_io, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)
            wav_file.writeframes(pcm_data)
        wav_io.seek(0)
        return wav_io

    pcm_buffer = bytearray()

    while True:
        try:
            msg = await websocket.receive()
            if msg["type"] == "websocket.disconnect":
                break

            user_text = ""
            if msg.get("text"):
                text_content = msg.get("text")
                if text_content.strip() in ["_END_OF_SPEECH_", "_INTERRUPT_"]:
                    if text_content.strip() == "_END_OF_SPEECH_":
                        break
                    continue

                try:
                    data = json.loads(text_content)
                    if isinstance(data, dict):
                        if data.get("type") == "end_of_speech":
                            break
                        elif data.get("type") == "interrupt":
                            continue
                except:
                    pass
                user_text = text_content

            elif msg.get("bytes"):
                audio_bytes = msg["bytes"]
                if len(audio_bytes) <= 10:
                    continue
                
                pcm_buffer.extend(audio_bytes)
                
                # Accumulate at least 0.5 sec of PCM audio (24,000 bytes for 24kHz 16-bit mono)
                if len(pcm_buffer) < 24000:
                    continue

                wav_file = pcm_to_wav_file(bytes(pcm_buffer), sample_rate=24000)
                pcm_buffer.clear()

                try:
                    transcript_res = await client.audio.transcriptions.create(
                        model="whisper-1",
                        file=wav_file,
                        prompt="Miki, Hey Miki, Mentoring Intelligence for Key Insights"
                    )
                    user_text = normalize_miki_wakeword(transcript_res.text)
                except Exception as t_err:
                    print(f"⚠️ Transcription error: {t_err}", flush=True)

            if not user_text or not user_text.strip():
                continue

            print(f"👤 User (Speech/Text): {user_text}", flush=True)

            # ⚡ Fast Local Probable Q&A + QA Cache Lookup (Zero OpenAI LLM cost)
            qa_hit = await lookup_qa_feed(user_text, student_class=student_class)
            if qa_hit and qa_hit.get("answer"):
                qa_answer = qa_hit["answer"].strip()
                print(f"⚡ Miki ({qa_hit.get('source', 'PROBABLE_QA')}): {qa_answer}", flush=True)
                await websocket.send_text(json.dumps({"type": "text_response", "text": qa_answer}))
                await _send_tts_audio(websocket, qa_answer, voice="coral")
                continue

            await save_chat_event(student_id, session_id, "user", user_text)

            # Generate AI text response (with live web_search & textbook_search tools for current affairs)
            fallback_tools = [
                {
                    "type": "function",
                    "function": {
                        "name": "web_search",
                        "description": "Search live web and news for current affairs, current-year facts, and current officeholders (e.g., current Prime Minister, President, Chief Ministers, recent events).",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "The search query."}
                            },
                            "required": ["query"]
                        }
                    }
                },
                {
                    "type": "function",
                    "function": {
                        "name": "textbook_search",
                        "description": "Search for academic information in the student's textbooks.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "The concept or topic to search for."}
                            },
                            "required": ["query"]
                        }
                    }
                }
            ]

            chat_messages = [
                {"role": "system", "content": instructions},
                {"role": "user", "content": user_text}
            ]

            response = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=chat_messages,
                tools=fallback_tools,
                tool_choice="auto",
                temperature=0.5,
                max_tokens=220
            )

            msg = response.choices[0].message
            if getattr(msg, "tool_calls", None):
                chat_messages.append(msg)
                for tc in msg.tool_calls:
                    fn_name = tc.function.name
                    try:
                        fn_args = json.loads(tc.function.arguments or "{}")
                    except Exception:
                        fn_args = {}
                    query_str = fn_args.get("query", user_text)
                    print(f"🛠 Fallback Tool Call: {fn_name}({query_str})", flush=True)
                    if fn_name == "web_search":
                        tool_result = await ai_tutor_service.search_web(query_str)
                    elif fn_name == "textbook_search":
                        tool_result = await ai_tutor_service.get_relevant_context(student_class, query_str)
                    else:
                        tool_result = ""
                    chat_messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": tool_result or "No information found."
                    })

                response = await client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=chat_messages,
                    temperature=0.5,
                    max_tokens=220
                )

            ai_text = (response.choices[0].message.content or "").strip()
            print(f"🤖 Miki: {ai_text}", flush=True)

            if not is_time_sensitive_query(user_text) and ai_text:
                set_cached_qa_answer(user_text, student_class, ai_text, "VOICE")

            # Send text response back to Flutter / Client UI
            await websocket.send_text(json.dumps({"type": "text_response", "text": ai_text}))
            await save_chat_event(student_id, session_id, "assistant", ai_text)

            # Generate & stream audio speech (PCM 24kHz, cached for repeated phrases)
            await _send_tts_audio(websocket, ai_text, voice="coral")

            if hasattr(response, 'usage') and response.usage:
                from app.utils.ai_usage_logger import log_ai_usage
                await log_ai_usage(student_id, "Voice Assistant", "gpt-4o+tts", response.usage)

        except WebSocketDisconnect:
            break
        except Exception as e:
            logger.error(f"Fallback voice error: {e}")
            break

    try:
        if websocket.client_state.name != "DISCONNECTED":
            await websocket.close()
    except:
        pass


@router.websocket("/ws/{student_id}/{session_id}")
async def websocket_endpoint(websocket: WebSocket, student_id: str, session_id: str):
    # 1. Validate student_id
    try:
        s_oid = ObjectId(student_id)
    except:
        print(f"❌ WebSocket Rejected: Invalid student_id format ({student_id})", flush=True)
        await websocket.accept()
        await websocket.send_text(json.dumps({"type": "error", "code": "invalid_student_id", "message": "Invalid student_id format."}))
        await websocket.close(code=1003)
        return

    student = await db.students.find_one({"_id": s_oid})
    if not student:
        print(f"❌ WebSocket Rejected: Student ID {student_id} NOT FOUND in MongoDB.", flush=True)
        await websocket.accept()
        await websocket.send_text(json.dumps({"type": "error", "code": "student_not_found", "message": "Student not found."}))
        await websocket.close(code=1003)
        return

    from app.utils.usage_guard import check_and_use_quota
    
    # 2. Check initial quota (1 minute cost)
    try:
        await check_and_use_quota(student_id, "voice", cost=1)
    except HTTPException as e:
        print(f"❌ WebSocket Rejected for Student {student_id}: {e.detail}", flush=True)
        await websocket.accept()
        await websocket.send_text(json.dumps({"type": "error", "code": "insufficient_quota", "message": str(e.detail)}))
        await websocket.close(code=1008)
        return

    # 3. Accept connection and start the loop
    await websocket.accept()
    
    # Start a quota deduction loop (1 min every 60s)
    async def quota_loop():
        try:
            while True:
                await asyncio.sleep(60)
                await check_and_use_quota(student_id, "voice", cost=1)
        except HTTPException as e:
            try:
                print(f"⚠️ Voice Quota Exhausted Mid-Call for Student {student_id}", flush=True)
                await websocket.send_text(json.dumps({"type": "error", "code": "insufficient_quota", "message": str(e.detail)}))
                await websocket.close(code=1008)
            except:
                pass
        except Exception:
            pass
            
    quota_task = asyncio.create_task(quota_loop())
    
    try:
        await handle_realtime_voice(websocket, student_id, session_id, student)
    except Exception as e:
        print(f"⚠️ Realtime Voice API unavailable ({e}). Engaging High-Reliability Voice Engine...", flush=True)
        try:
            await handle_fallback_voice(websocket, student_id, session_id, student)
        except Exception as fb_err:
            logger.error(f"Voice engine error: {fb_err}")
    finally:
        quota_task.cancel()
