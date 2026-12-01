"""Browser voice assistant for the public Stupa website.

Deepgram streaming speech-to-text and text-to-speech around the existing website RAG
(``rag_pipeline``) and demo-request wizard (``demo_booking``). Entry point for the
browser is ``app/api/voice_routes.py``. Keep this package import-light: the demo
wizard imports ``spoken_input`` from here.
"""
