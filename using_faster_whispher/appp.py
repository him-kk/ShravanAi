"""
ShravanAI - Real-time Deaf-Friendly Captions
Complete Flask Application with ALL features
"""

from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, emit
from flask_cors import CORS  # ✅ ADDED
import numpy as np
import torch
import threading
import queue
import time
import io
import wave
import logging
from datetime import datetime
import base64
import os
import subprocess
import re
from collections import deque
from dotenv import load_dotenv

load_dotenv()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)  # ✅ ADDED - Enable CORS
app.config['SECRET_KEY'] = 'shravan-ai-secret-key-2024'
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024

OPENAI_API_KEY = os.getenv('OPENAI_API_KEY')
if not OPENAI_API_KEY:
    logger.warning("OPENAI_API_KEY not found in .env file")

# ✅ FIXED - Enhanced SocketIO configuration
socketio = SocketIO(
    app, 
    cors_allowed_origins="*",
    async_mode='threading',
    ping_timeout=60,
    ping_interval=25,
    logger=True,
    engineio_logger=True,
    allow_upgrades=True,
    transports=['websocket', 'polling']
)

# ============================================================================
# GLOBAL CONFIGURATION
# ============================================================================

SAMPLE_RATE = 16000
BUFFER_SIZE_SECONDS = 5
OVERLAP_SECONDS = 2
VAD_THRESHOLD = 0.5
CHUNK_SIZE = int(SAMPLE_RATE * 0.5)  # 500ms chunks

# Processing queues
audio_queue = queue.Queue(maxsize=100)
processing_active = {}

# ============================================================================
# VAD (VOICE ACTIVITY DETECTION) - SILERO VAD
# ============================================================================

class VADProcessor:
    """Voice Activity Detection using Silero VAD"""
    
    def __init__(self):
        self.model = None
        self.utils = None
        self.load_model()
        
    def load_model(self):
        """Load Silero VAD model"""
        try:
            logger.info("Loading Silero VAD model...")
            model, utils = torch.hub.load(
                repo_or_dir='snakers4/silero-vad',
                model='silero_vad',
                force_reload=False
            )
            self.model = model
            self.utils = utils
            logger.info("VAD model loaded successfully")
        except Exception as e:
            logger.error(f"Error loading VAD: {e}")
            logger.warning("VAD will be disabled")
            
    def detect_speech(self, audio_data, sample_rate=16000):
        """
        Detect if audio contains speech
        
        Args:
            audio_data: numpy array or torch tensor
            sample_rate: sample rate
            
        Returns:
            bool: True if speech detected
        """
        if self.model is None:
            return True  # If VAD not loaded, assume speech
            
        try:
            # Convert to torch tensor if needed
            if isinstance(audio_data, np.ndarray):
                audio_tensor = torch.from_numpy(audio_data).float()
            else:
                audio_tensor = audio_data
                
            # Get speech probability
            speech_prob = self.model(audio_tensor, sample_rate).item()
            
            return speech_prob > VAD_THRESHOLD
            
        except Exception as e:
            logger.error(f"VAD error: {e}")
            return True
            
    def get_speech_timestamps(self, audio_data, sample_rate=16000):
        """Get timestamps of speech segments"""
        if self.model is None or self.utils is None:
            return [(0, len(audio_data))]
            
        try:
            get_speech_timestamps = self.utils[0]
            
            if isinstance(audio_data, np.ndarray):
                audio_tensor = torch.from_numpy(audio_data).float()
            else:
                audio_tensor = audio_data
                
            timestamps = get_speech_timestamps(
                audio_tensor,
                self.model,
                sampling_rate=sample_rate,
                threshold=VAD_THRESHOLD
            )
            
            return [(ts['start'], ts['end']) for ts in timestamps]
            
        except Exception as e:
            logger.error(f"Error getting speech timestamps: {e}")
            return [(0, len(audio_data))]

# ============================================================================
# OVERLAP BUFFER MANAGER
# ============================================================================

class OverlapBufferManager:
    """Manages overlapping audio buffers for continuous transcription"""
    
    def __init__(self, buffer_size=5, overlap=2, sample_rate=16000):
        self.buffer_size = buffer_size  # seconds
        self.overlap = overlap  # seconds
        self.sample_rate = sample_rate
        self.buffer = deque(maxlen=buffer_size * sample_rate)
        self.last_transcribed_time = 0
        
    def add_audio(self, audio_chunk):
        """Add audio chunk to buffer"""
        if isinstance(audio_chunk, bytes):
            audio_chunk = np.frombuffer(audio_chunk, dtype=np.int16).astype(np.float32) / 32768.0
            
        self.buffer.extend(audio_chunk)
        
    def get_transcription_chunk(self):
        """Get audio chunk ready for transcription with overlap"""
        if len(self.buffer) < self.sample_rate:
            return None
            
        # Get full buffer as numpy array
        audio_array = np.array(self.buffer)
        
        # Calculate overlap start point
        overlap_samples = int(self.overlap * self.sample_rate)
        
        return audio_array
        
    def clear_old_audio(self):
        """Remove audio older than overlap period"""
        overlap_samples = int(self.overlap * self.sample_rate)
        
        if len(self.buffer) > overlap_samples:
            # Keep only overlap amount
            new_buffer = deque(
                list(self.buffer)[-overlap_samples:],
                maxlen=self.buffer_size * self.sample_rate
            )
            self.buffer = new_buffer

# ============================================================================
# FASTER-WHISPER TRANSCRIBER
# ============================================================================

class FasterWhisperTranscriber:
    """Real-time transcription using Faster-Whisper"""
    
    def __init__(self, model_size='base'):
        self.model = None
        self.model_size = model_size
        self.device = 'cuda' if torch.cuda.is_available() else 'cpu'
        self.compute_type = 'float16' if self.device == 'cuda' else 'int8'
        self.load_model()
        
    def load_model(self):
        """Load Faster-Whisper model"""
        try:
            from faster_whisper import WhisperModel
            
            logger.info(f"Loading Faster-Whisper {self.model_size} on {self.device}...")
            
            self.model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type,
                num_workers=2
            )
            
            logger.info("Faster-Whisper loaded successfully")
            
        except ImportError:
            logger.warning("faster-whisper not installed, using standard whisper")
            self._load_standard_whisper()
        except Exception as e:
            logger.error(f"Error loading Faster-Whisper: {e}")
            self._load_standard_whisper()
            
    def _load_standard_whisper(self):
        """Fallback to standard Whisper"""
        try:
            import whisper
            logger.info(f"Loading standard Whisper {self.model_size}...")
            self.model = whisper.load_model(self.model_size)
            self.use_standard = True
            logger.info("Standard Whisper loaded")
        except Exception as e:
            logger.error(f"Failed to load Whisper: {e}")
            self.model = None
            
    def transcribe(self, audio_array, language='hi'):
        """
        Transcribe audio chunk
        
        Args:
            audio_array: numpy array of audio samples
            language: language code
            
        Returns:
            str: transcribed text
        """
        if self.model is None:
            return self._demo_transcribe(language)
            
        try:
            # Save to temporary WAV
            import tempfile
            
            with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
                temp_path = f.name
                
            # Write WAV file
            import scipy.io.wavfile as wavfile
            audio_int16 = (audio_array * 32767).astype(np.int16)
            wavfile.write(temp_path, SAMPLE_RATE, audio_int16)
            
            # Transcribe
            if hasattr(self, 'use_standard') and self.use_standard:
                result = self.model.transcribe(temp_path, language=language, fp16=False)
                text = result['text']
            else:
                segments, info = self.model.transcribe(
                    temp_path,
                    language=language,
                    beam_size=1,
                    vad_filter=False
                )
                text = ' '.join([seg.text for seg in segments])
            
            # Cleanup
            os.remove(temp_path)
            
            return text.strip()
            
        except Exception as e:
            logger.error(f"Transcription error: {e}")
            return ""
            
    def _demo_transcribe(self, language):
        """Demo transcription for testing"""
        demo_texts = {
            'hi': 'भारतीय संविधान सभी नागरिकों को समान अधिकार देता है',
            'en': 'The Indian Constitution provides equal rights to all citizens',
            'ta': 'இந்திய அரசியலமைப்பு அனைத்து குடிமக்களுக்கும் சம உரிமைகளை வழங்குகிறது',
            'te': 'భారత రాజ్యాంగం పౌరులందరికీ సమాన హక్కులను అందిస్తుంది',
            'bn': 'ভারতীয় সংবিধান সকল নাগরিককে সমান অধিকার প্রদান করে',
            'mr': 'भारतीय संविधान सर्व नागरिकांना समान अधिकार देते'
        }
        return demo_texts.get(language, demo_texts['en'])


class OpenAITranslator:
    """Translation using OpenAI GPT for Indian languages (OpenAI v1.0+)"""
    
    def __init__(self):
        self.client = None
        self.api_key = None
        self.setup_api()
        
    def setup_api(self):
        """Setup OpenAI API"""
        try:
            from openai import OpenAI
            import httpx
            
            # Get API key from environment variable
            self.api_key = os.getenv('OPENAI_API_KEY')
            
            if not self.api_key:
                logger.warning("⚠️ OpenAI API key not found in environment")
                return
                
            if self.api_key.startswith("sk-proj-") or self.api_key.startswith("sk-"):
                # Create custom HTTP client without proxies parameter
                http_client = httpx.Client(
                    timeout=30.0,
                    limits=httpx.Limits(max_keepalive_connections=5, max_connections=10)
                )
                
                # Initialize OpenAI client with custom HTTP client
                self.client = OpenAI(
                    api_key=self.api_key,
                    http_client=http_client
                )
                logger.info("✅ OpenAI API initialized successfully")
            else:
                logger.warning("⚠️ Invalid OpenAI API key format")
                
        except ImportError as e:
            logger.error(f" Missing package: {e}")
            logger.error("Run: pip install openai>=1.0.0 httpx")
        except Exception as e:
            logger.error(f" OpenAI setup error: {e}")
            import traceback
            logger.error(traceback.format_exc())
            
    def translate(self, text, source_lang='en', target_lang='hi'):
        """
        Translate text using OpenAI Chat API
        
        Args:
            text: source text
            source_lang: source language code
            target_lang: target language code
            
        Returns:
            str: translated text
        """
        if not text or not text.strip():
            return text
            
        if source_lang == target_lang:
            logger.info(f" Same language ({source_lang}), skipping translation")
            return text
            
        if not self.client:
            logger.warning(" OpenAI client not configured, returning original text")
            return text
            
        try:
            # Language name mapping
            lang_names = {
                'hi': 'Hindi',
                'bn': 'Bengali',
                'te': 'Telugu',
                'ta': 'Tamil',
                'mr': 'Marathi',
                'ml': 'Malayalam',
                'kn': 'Kannada',
                'or': 'Odia',
                'gu': 'Gujarati',
                'pa': 'Punjabi',
                'en': 'English'
            }
            
            source_name = lang_names.get(source_lang, 'English')
            target_name = lang_names.get(target_lang, 'Hindi')
            
            logger.info(f" Translating: {source_name} → {target_name}")
            logger.info(f"   Input: '{text[:50]}...'")
            
            # Use OpenAI Chat API (v1.0+ syntax)
            response = self.client.chat.completions.create(
                model="gpt-3.5-turbo",
                messages=[
                    {
                        "role": "system",
                        "content": f"You are a professional translator. Translate text from {source_name} to {target_name}. Provide ONLY the translation, no explanations or additional text."
                    },
                    {
                        "role": "user",
                        "content": text
                    }
                ],
                max_tokens=300,
                temperature=0.3
            )
            
            translated = response.choices[0].message.content.strip()
            
            logger.info(f" Translation result: '{translated[:50]}...'")
            
            # Validate translation
            if not translated or translated.lower() == text.lower():
                logger.warning(" Translation returned same/empty text")
                return text
            
            return translated
            
        except Exception as e:
            logger.error(f" OpenAI translation error: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return text


# ============================================================================
# ALSO UPDATE THE TRANSCRIBER METHOD - Add proper language forcing
# Replace the transcribe method in FasterWhisperTranscriber class
# ============================================================================

def transcribe_fixed(self, audio_array, language='hi'):
    """
    Transcribe audio chunk with FORCED language
    
    Args:
        audio_array: numpy array of audio samples
        language: language code (will be ENFORCED)
        
    Returns:
        str: transcribed text in the specified language
    """
    if self.model is None:
        return self._demo_transcribe(language)
        
    try:
        # Save to temporary WAV
        import tempfile
        import scipy.io.wavfile as wavfile
        
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
            temp_path = f.name
            
        # Write WAV file
        audio_int16 = (audio_array * 32767).astype(np.int16)
        wavfile.write(temp_path, SAMPLE_RATE, audio_int16)
        
        # Transcribe with FORCED language
        if hasattr(self, 'use_standard') and self.use_standard:
            # Standard Whisper
            logger.info(f"🎤 Standard Whisper: language={language}")
            result = self.model.transcribe(
                temp_path, 
                language=language,
                task='transcribe',  #  CRITICAL: Don't translate to English!
                fp16=False,
                verbose=False
            )
            text = result['text']
        else:
            # Faster-Whisper
            logger.info(f" Faster-Whisper: language={language}")
            segments, info = self.model.transcribe(
                temp_path,
                language=language,
                task='transcribe',  #  CRITICAL: Force transcription, not translation
                beam_size=5,
                best_of=5,
                temperature=0.0,
                vad_filter=False,
                word_timestamps=False
            )
            text = ' '.join([seg.text for seg in segments])
            
            # Log detected language
            logger.info(f" Detected: {info.language} | Requested: {language}")
            if info.language != language:
                logger.warning(f" Language mismatch detected!")
        
        # Cleanup
        try:
            os.remove(temp_path)
        except:
            pass
        
        text = text.strip()
        logger.info(f" Transcribed: '{text[:80]}...'")
        return text
        
    except Exception as e:
        logger.error(f" Transcription error: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return ""


# ============================================================================
# ALSO UPDATE THE TRANSCRIBER - Add task='transcribe' parameter
# Replace the transcribe method (around line 246) with this:
# ============================================================================

def transcribe(self, audio_array, language='hi'):
    """
    Transcribe audio chunk with FORCED language
    
    Args:
        audio_array: numpy array of audio samples
        language: language code (will be ENFORCED)
        
    Returns:
        str: transcribed text in the specified language
    """
    if self.model is None:
        return self._demo_transcribe(language)
        
    try:
        # Save to temporary WAV
        import tempfile
        
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
            temp_path = f.name
            
        # Write WAV file
        import scipy.io.wavfile as wavfile
        audio_int16 = (audio_array * 32767).astype(np.int16)
        wavfile.write(temp_path, SAMPLE_RATE, audio_int16)
        
        # Transcribe with FORCED language
        if hasattr(self, 'use_standard') and self.use_standard:
            # Standard Whisper
            logger.info(f" Standard Whisper: language={language}")
            result = self.model.transcribe(
                temp_path, 
                language=language,
                task='transcribe',  #  CRITICAL: Don't translate to English!
                fp16=False,
                verbose=False
            )
            text = result['text']
        else:
            # Faster-Whisper
            logger.info(f" Faster-Whisper: language={language}")
            segments, info = self.model.transcribe(
                temp_path,
                language=language,
                task='transcribe',  #  CRITICAL: Force transcription, not translation
                beam_size=5,
                best_of=5,
                temperature=0.0,
                vad_filter=False
            )
            text = ' '.join([seg.text for seg in segments])
            
            # Log detected language
            logger.info(f" Detected: {info.language} | Requested: {language}")
            if info.language != language:
                logger.warning(f" Language mismatch!")
        
        # Cleanup
        os.remove(temp_path)
        
        text = text.strip()
        logger.info(f" Transcribed: '{text[:80]}...'")
        return text
        
    except Exception as e:
        logger.error(f" Transcription error: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return ""



# ============================================================================
# TEXT SIMPLIFIER (DEAF-FRIENDLY)
# ============================================================================

class DeafFriendlySimplifier:
    """Simplifies text for Deaf and hard-of-hearing users"""
    
    def __init__(self):
        self.model = None
        self.tokenizer = None
        self.load_model()
        
    def load_model(self):
        """Load T5-small for simplification"""
        try:
            from transformers import T5ForConditionalGeneration, T5Tokenizer
            
            logger.info("Loading T5 simplification model...")
            
            self.tokenizer = T5Tokenizer.from_pretrained('t5-small')
            self.model = T5ForConditionalGeneration.from_pretrained('t5-small')
            
            if torch.cuda.is_available():
                self.model = self.model.cuda()
                
            logger.info("T5 simplification model loaded")
            
        except Exception as e:
            logger.error(f"Error loading T5: {e}")
            logger.warning("Using rule-based simplification only")
            
    def simplify(self, text, level='medium', language='en'):
        """
        Simplify text
        
        Args:
            text: original text
            level: low, medium, high
            language: language code
            
        Returns:
            str: simplified text
        """
        if not text:
            return text
            
        # Rule-based simplification (always applied)
        simplified = self._rule_based_simplify(text, level, language)
        
        # AI simplification (if model available and English)
        if self.model and language == 'en' and level == 'high':
            simplified = self._ai_simplify(simplified)
            
        return simplified
        
    def _rule_based_simplify(self, text, level, language):
        """Rule-based text simplification"""
        # Remove filler words
        fillers = {
            'en': ['actually', 'however', 'therefore', 'moreover', 'furthermore'],
            'hi': ['वास्तव में', 'हालांकि', 'इसलिए']
        }
        
        for filler in fillers.get(language, []):
            text = re.sub(rf'\b{filler}\b', '', text, flags=re.IGNORECASE)
        
        # Break long sentences
        if level in ['medium', 'high']:
            sentences = re.split(r'[।.!?]+', text)
            if len(sentences) > 2:
                text = '. '.join(sentences[:2]) + '.'
        
        # Replace complex words (language-specific)
        replacements = {
            'hi': {
                'महत्वपूर्ण': 'जरूरी',
                'प्रदान': 'देना',
                'नागरिक': 'लोग',
                'संविधान': 'कानून',
                'अधिकार': 'हक'
            },
            'en': {
                'establish': 'make',
                'provide': 'give',
                'constitution': 'main law',
                'citizen': 'person',
                'significant': 'important'
            }
        }
        
        if level == 'high':
            for old, new in replacements.get(language, {}).items():
                text = text.replace(old, new)
                
        # Clean up extra spaces
        text = ' '.join(text.split())
        
        return text.strip()
        
    def _ai_simplify(self, text):
        """AI-based simplification using T5"""
        try:
            input_text = f"simplify: {text}"
            
            inputs = self.tokenizer(
                input_text,
                return_tensors='pt',
                max_length=256,
                truncation=True
            )
            
            if torch.cuda.is_available():
                inputs = {k: v.cuda() for k, v in inputs.items()}
            
            outputs = self.model.generate(
                **inputs,
                max_length=128,
                num_beams=4,
                early_stopping=True
            )
            
            simplified = self.tokenizer.decode(outputs[0], skip_special_tokens=True)
            
            return simplified.strip()
            
        except Exception as e:
            logger.error(f"AI simplification error: {e}")
            return text

# ============================================================================
# AUDIO PROCESSING PIPELINE
# ============================================================================

class AudioPipelineProcessor:
    """Complete audio processing pipeline"""
    
    def __init__(self, session_id):
        self.session_id = session_id
        self.vad = VADProcessor()
        self.buffer_manager = OverlapBufferManager()
        self.transcriber = FasterWhisperTranscriber('base')
        self.translator = OpenAITranslator()  # ✅ Using OpenAI now
        self.simplifier = DeafFriendlySimplifier()
        self.is_active = True
        self.language = 'hi'
        self.target_language = 'hi'
        self.simplification_level = 'medium'
        self.last_transcript = ""
        
    def process_audio_chunk(self, audio_data):
        """Process single audio chunk through complete pipeline"""
        try:
            # Convert to numpy array
            if isinstance(audio_data, bytes):
                audio_array = np.frombuffer(audio_data, dtype=np.int16).astype(np.float32) / 32768.0
            else:
                audio_array = audio_data
            
            # 1. VAD - Check if speech present
            has_speech = self.vad.detect_speech(audio_array, SAMPLE_RATE)
            
            if not has_speech:
                logger.debug("No speech detected in chunk")
                return None
            
            # 2. Add to overlap buffer
            self.buffer_manager.add_audio(audio_array)
            
            # 3. Get transcription chunk
            trans_chunk = self.buffer_manager.get_transcription_chunk()
            
            if trans_chunk is None or len(trans_chunk) < SAMPLE_RATE:
                return None
            
            # 4. Transcribe
            logger.info(f"Transcribing audio in language: {self.language}...")
            original_text = self.transcriber.transcribe(trans_chunk, self.language)
            
            if not original_text or original_text == self.last_transcript:
                return None
                
            self.last_transcript = original_text
            logger.info(f"Original transcription: {original_text}")
            
            # 5. Translate (ALWAYS translate if target is different OR if English to Hindi)
            # Detect if original is English and translate to Hindi
            translated_text = original_text
            
            if self.target_language != self.language or (self.language == 'en' and self.target_language == 'hi'):
                logger.info(f"Translating from {self.language} to {self.target_language}...")
                try:
                    translated_text = self.translator.translate(
                        original_text,
                        self.language,
                        self.target_language
                    )
                    logger.info(f"Translated text: {translated_text}")
                except Exception as e:
                    logger.error(f"Translation failed: {e}")
                    translated_text = original_text
            
            # 6. Simplify
            logger.info("Simplifying text...")
            simplified_text = self.simplifier.simplify(
                translated_text,
                self.simplification_level,
                self.target_language
            )
            
            # 7. Clear old buffer
            self.buffer_manager.clear_old_audio()
            
            # Return result
            result = {
                'original': original_text,
                'translated': translated_text,
                'simplified': simplified_text,
                'language': self.target_language,
                'timestamp': time.time()
            }
            
            logger.info(f"Caption generated - Original: {original_text[:30]}... | Translated: {translated_text[:30]}...")
            
            return result
            
        except Exception as e:
            logger.error(f"Pipeline error: {e}")
            return None

# ============================================================================
# YOUTUBE AUDIO EXTRACTOR
# ============================================================================

class YouTubeAudioExtractor:
    """Extract audio from YouTube live/video"""
    
    @staticmethod
    def extract_audio_stream(url, callback):
        """Extract and stream audio from YouTube URL"""
        try:
            import yt_dlp
            
            logger.info(f"Extracting audio from YouTube: {url}")
            
            ydl_opts = {
                'format': 'bestaudio/best',
                'quiet': True,
                'no_warnings': True
            }
            
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                audio_url = info['url']
                
                logger.info(f"Got audio URL, starting stream...")
                
                # Use ffmpeg to stream audio
                cmd = [
                    'ffmpeg',
                    '-i', audio_url,
                    '-f', 'wav',
                    '-ar', str(SAMPLE_RATE),
                    '-ac', '1',
                    '-'
                ]
                
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=CHUNK_SIZE * 2
                )
                
                # Read and callback chunks
                chunk_size = CHUNK_SIZE * 2  # bytes
                
                while True:
                    chunk = process.stdout.read(chunk_size)
                    if not chunk:
                        break
                        
                    callback(chunk)
                    time.sleep(0.1)
                    
        except Exception as e:
            logger.error(f"YouTube extraction error: {e}")

# ============================================================================
# BACKGROUND PROCESSING WORKER
# ============================================================================

def audio_processing_worker(session_id):
    """Background worker for processing audio"""
    logger.info(f"Starting worker for session {session_id}")
    
    processor = AudioPipelineProcessor(session_id)
    processing_active[session_id] = processor
    
    while processor.is_active and session_id in processing_active:
        try:
            # Get audio from queue
            audio_data = audio_queue.get(timeout=1)
            
            if audio_data.get('session_id') != session_id:
                continue
            
            # Update settings
            processor.language = audio_data.get('language', 'hi')
            processor.target_language = audio_data.get('target_language', 'hi')
            processor.simplification_level = audio_data.get('simplification', 'medium')
            
            # Process
            result = processor.process_audio_chunk(audio_data['audio'])
            
            if result:
                # Send to frontend via WebSocket
                socketio.emit('caption_update', result, room=session_id)
                
        except queue.Empty:
            continue
        except Exception as e:
            logger.error(f"Worker error: {e}")
            time.sleep(0.5)
    
    logger.info(f"Worker stopped for session {session_id}")

# ============================================================================
# FLASK ROUTES
# ============================================================================

@app.route('/')
def index():
    """Main page"""
    return render_template('index.html')

@app.route('/api/languages')
def get_languages():
    """Get supported languages"""
    languages = [
        {'code': 'hi', 'name': 'Hindi - हिंदी'},
        {'code': 'bn', 'name': 'Bengali - বাংলা'},
        {'code': 'te', 'name': 'Telugu - తెలుగు'},
        {'code': 'ta', 'name': 'Tamil - தமிழ்'},
        {'code': 'mr', 'name': 'Marathi - मराठी'},
        {'code': 'ml', 'name': 'Malayalam - മലയാളം'},
        {'code': 'kn', 'name': 'Kannada - ಕನ್ನಡ'},
        {'code': 'or', 'name': 'Odia - ଓଡ଼ିଆ'},
        {'code': 'en', 'name': 'English'}
    ]
    return jsonify(languages)

@app.route('/api/upload-audio', methods=['POST'])
def upload_audio():
    """Handle audio chunk upload"""
    try:
        audio_file = request.files.get('audio')
        session_id = request.form.get('session_id')
        language = request.form.get('language', 'hi')
        target_language = request.form.get('target_language', 'hi')
        simplification = request.form.get('simplification', 'medium')
        
        if not audio_file or not session_id:
            return jsonify({'error': 'Missing data'}), 400
        
        # Read audio
        audio_data = audio_file.read()
        
        # Add to queue
        audio_queue.put({
            'session_id': session_id,
            'audio': audio_data,
            'language': language,
            'target_language': target_language,
            'simplification': simplification
        })
        
        return jsonify({'status': 'queued'})
        
    except Exception as e:
        logger.error(f"Upload error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/youtube', methods=['POST'])
def process_youtube():
    """Process YouTube URL"""
    try:
        data = request.json
        url = data.get('url')
        session_id = data.get('session_id')
        
        if not url or not session_id:
            return jsonify({'error': 'Missing data'}), 400
        
        # Start YouTube processing in background
        def youtube_worker():
            def audio_callback(chunk):
                audio_queue.put({
                    'session_id': session_id,
                    'audio': chunk,
                    'language': data.get('language', 'hi'),
                    'target_language': data.get('target_language', 'hi'),
                    'simplification': data.get('simplification', 'medium')
                })
            
            YouTubeAudioExtractor.extract_audio_stream(url, audio_callback)
        
        thread = threading.Thread(target=youtube_worker, daemon=True)
        thread.start()
        
        return jsonify({'status': 'started'})
        
    except Exception as e:
        logger.error(f"YouTube error: {e}")
        return jsonify({'error': str(e)}), 500

# ============================================================================
# WEBSOCKET HANDLERS
# ============================================================================

@socketio.on('connect')
def handle_connect():
    """Handle client connection"""
    session_id = request.sid
    logger.info(f"Client connected: {session_id}")
    
    # Start processing worker
    worker_thread = threading.Thread(
        target=audio_processing_worker,
        args=(session_id,),
        daemon=True
    )
    worker_thread.start()
    
    emit('connected', {'session_id': session_id})

@socketio.on('disconnect')
def handle_disconnect():
    """Handle disconnection"""
    session_id = request.sid
    
    if session_id in processing_active:
        processing_active[session_id].is_active = False
        del processing_active[session_id]
    
    logger.info(f"Client disconnected: {session_id}")

@socketio.on('audio_chunk')
def handle_audio_chunk(data):
    """Handle real-time audio chunk via WebSocket"""
    try:
        session_id = request.sid
        
        # Decode base64 audio
        audio_b64 = data.get('audio')
        audio_data = base64.b64decode(audio_b64)
        
        # Add to queue
        audio_queue.put({
            'session_id': session_id,
            'audio': audio_data,
            'language': data.get('language', 'hi'),
            'target_language': data.get('target_language', 'hi'),
            'simplification': data.get('simplification', 'medium')
        })
        
    except Exception as e:
        logger.error(f"WebSocket audio error: {e}")
        emit('error', {'message': str(e)})

# ============================================================================
# MAIN
# ============================================================================

if __name__ == '__main__':
    # Create directories
    os.makedirs('templates', exist_ok=True)
    os.makedirs('static', exist_ok=True)
    os.makedirs('logs', exist_ok=True)
    
    logger.info("="*60)
    logger.info("  ShravanAI - Real-time Deaf-Friendly Captions")
    logger.info("="*60)
    logger.info(f"GPU Available: {torch.cuda.is_available()}")
    logger.info("Starting server...")
    
    socketio.run(app, debug=True, host='0.0.0.0', port=5000)