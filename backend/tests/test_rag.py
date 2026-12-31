import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

_TMP_DB_DIR = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DB_DIR.name) / 'test_rag.db'}"

import numpy as np
from fastapi.testclient import TestClient

import clinical_rag_agent
import main as app_main
import rag_processing
import db as app_db
from db import SessionLocal, init_db
from models import AuthToken, ChatConversation, ChatMessage, User


def tearDownModule():
    app_db.engine.dispose()
    _TMP_DB_DIR.cleanup()


class FakeAsyncModels:
    def __init__(self, chunks):
        self._chunks = chunks
        self.calls = []

    async def generate_content_stream(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})

        async def _gen():
            for text in self._chunks:
                yield SimpleNamespace(text=text)

        return _gen()


class FakeGenAIClient:
    def __init__(self, chunks):
        self.models_api = FakeAsyncModels(chunks)
        self.aio = SimpleNamespace(models=self.models_api)


class TestRAGProcessing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rag_processing.initialize_vector_database(
            rag_processing.ENCODED_DIR, rag_processing.PROCESSED_JSON_DIR
        )
        cls.records = rag_processing.get_clinical_chunks()

    def test_dataset_and_manifest_integrity(self):
        self.assertEqual(len(self.records), 270)
        self.assertIsNotNone(rag_processing.vector_database)
        self.assertEqual(rag_processing.vector_database.shape, (270, 3072))
        norms = np.linalg.norm(rag_processing.vector_database, axis=1)
        self.assertTrue(np.allclose(norms, 1.0, atol=1e-4))
        self.assertTrue(rag_processing.get_rag_status()["bm25_ready"])

    def test_bm25_and_abbreviation_recall(self):
        queries = [
            ("What is the treatment for malaria?", "malaria"),
            ("How do you manage PUD?", "peptic ulcer"),
            ("ANC schedule and goals", "antenatal care"),
            ("CML clinical features", "chronic myeloid leukaemia"),
            ("anemia in pregnancy treatment", "anemia in pregnancy"),
            ("pediatric sickle cell disease crisis", "sickle cell"),
            ("diarrhea cholera rehydration ORS", "cholera"),
            ("snake bite antivenom management", "snake bite"),
            ("vitamin A deficiency treatment", "vitamin a deficiency"),
            ("vitamin K deficiency bleeding", "vitamin k deficiency bleeding"),
            ("COPD COAD management", "chronic obstructive airways disease"),
            ("artemether-lumefantrine dosing", "malaria"),
            ("typhoid fever enteric fever", "typhoid"),
            ("pulmonary TB tuberculosis treatment", "tuberculosis"),
            ("lockjaw tetanus", "tetanus"),
        ]
        top1_hits = 0
        top3_hits = 0
        for query, expected_substr in queries:
            results = rag_processing.retrieve_chunks(query, top_k=5, use_dense=False)
            self.assertTrue(results, f"No results for {query!r}")
            names = [r["condition_name"].lower() for r in results]
            if expected_substr in names[0]:
                top1_hits += 1
            if any(expected_substr in n for n in names[:3]):
                top3_hits += 1
            else:
                self.fail(f"Expected {expected_substr!r} in top 3 for {query!r}, got {names[:3]}")

        self.assertGreaterEqual(top1_hits / len(queries), 0.85, f"Top-1 too low: {top1_hits}/{len(queries)}")
        self.assertEqual(top3_hits, len(queries))

    def test_hybrid_rrf_with_proxy_vector(self):
        # Use the stored Malaria vector as a proxy query vector (offline test without API key)
        malaria_idx = next(
            i for i, r in enumerate(self.records) if r["filename"] == "Malaria.toon"
        )
        proxy_vec = rag_processing.vector_database[malaria_idx]
        results = rag_processing.retrieve_chunks(
            "fever chills artemether lumefantrine",
            top_k=5,
            query_vector=proxy_vec,
            use_dense=True,
        )
        self.assertEqual(len(results), 5)
        self.assertEqual(results[0]["filename"], "Malaria.toon")
        self.assertEqual(results[0]["retrieval_mode"], "hybrid")
        self.assertEqual(results[0]["overall_confidence"], "high")
        self.assertIsNotNone(results[0]["dense_score"])

    def test_near_duplicate_deduplication(self):
        for query in [
            "scorpion sting treatment",
            "poliomyelitis clinical features",
            "neonatal jaundice treatment",
            "vitamin k deficiency bleeding newborn",
        ]:
            results = rag_processing.retrieve_chunks(query, top_k=5, use_dense=False)
            names = [r["condition_name"].strip().lower() for r in results]
            # Exact / near-identical copies must not take multiple slots in top-k
            self.assertEqual(
                len(names),
                len(set(names)),
                f"Duplicate condition returned for {query!r}: {[r['filename'] for r in results]}",
            )

    def test_graceful_fallback_when_embedding_api_fails(self):
        with patch.object(
            rag_processing, "embed_text", side_effect=RuntimeError("API quota exceeded")
        ):
            results = rag_processing.retrieve_chunks("malaria treatment", top_k=3, use_dense=True)
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]["retrieval_mode"], "bm25_fallback")
        self.assertIn("malaria", results[0]["condition_name"].lower())

    def test_unrelated_query_has_low_or_no_confidence(self):
        results = rag_processing.retrieve_chunks(
            "best python framework for kubernetes microservices",
            top_k=3,
            use_dense=False,
        )
        if results:
            self.assertIn(results[0]["overall_confidence"], {"none", "low"})

    def test_context_formatting_clean_and_budgeted(self):
        results = rag_processing.retrieve_chunks("malaria treatment", top_k=5, use_dense=False)
        formatted = rag_processing.format_retrieved_context(results, max_chars=4500)
        self.assertIn("[Source 1:", formatted)
        self.assertNotIn(".toon", formatted)
        self.assertNotIn("null", formatted.lower())
        self.assertLessEqual(len(formatted), 5500)

        # Verify duplicate feature like "Pallor" in Malaria.json is deduplicated
        malaria_ctx = next(r["content"] for r in results if r["filename"] == "Malaria.toon")
        self.assertEqual(malaria_ctx.count("Pallor"), 1)

    def test_followup_query_contextualization(self):
        history = [
            {"role": "user", "content": "What is malaria?"},
            {"role": "assistant", "content": "Malaria is a protozoan disease..."},
        ]
        aug = rag_processing.contextualize_query("What about in pregnant women?", history)
        self.assertIn("malaria", aug.lower())
        self.assertIn("pregnant", aug.lower())

        # Standalone query mentioning another known condition should NOT inherit malaria
        standalone = rag_processing.contextualize_query("How do you treat cholera?", history)
        self.assertNotIn("malaria", standalone.lower())

        # Standalone multi-word query containing generic words like "treatment" should NOT inherit malaria
        standalone_generic = rag_processing.contextualize_query(
            "What is the treatment for high blood pressure in adults?", history
        )
        self.assertNotIn("malaria", standalone_generic.lower())

    def test_rate_limiter_and_query_cache(self):
        limiter = rag_processing.EmbeddingRateLimiter(rpm_limit=10, tpm_limit=100, rpd_limit=2)
        limiter.acquire("hello")
        limiter.acquire("world")
        with self.assertRaises(RuntimeError):
            limiter.acquire("exceeds rpd")

        cache = rag_processing.QueryEmbeddingCache(max_size=2, ttl_seconds=60)
        v1 = np.array([1.0, 0.0], dtype=np.float32)
        v2 = np.array([0.0, 1.0], dtype=np.float32)
        v3 = np.array([1.0, 1.0], dtype=np.float32)
        cache.set("m", "RETRIEVAL_QUERY", "Malaria", v1)
        cache.set("m", "RETRIEVAL_QUERY", "Cholera", v2)
        self.assertTrue(np.allclose(cache.get("m", "RETRIEVAL_QUERY", "  malaria "), v1))
        cache.set("m", "RETRIEVAL_QUERY", "Typhoid", v3)
        self.assertIsNone(cache.get("m", "RETRIEVAL_QUERY", "Cholera"))

    def test_retrieve_similar_chunks_backward_compat(self):
        with patch.object(rag_processing, "embed_text", side_effect=RuntimeError("offline")):
            idxs = rag_processing.retrieve_similar_chunks("cholera treatment", top_k=3)
        self.assertEqual(len(idxs), 3)
        self.assertTrue(np.issubdtype(idxs.dtype, np.integer))


class TestClinicalRAGAgent(unittest.TestCase):
    def test_system_instruction_and_multiturn_structure(self):
        fake_client = FakeGenAIClient(["Direct ", "answer."])
        agent = clinical_rag_agent.ClinicalRAGAgent(client=fake_client)

        self.assertNotIn("call the retrieval tool", agent.instructions.lower())

        history = [
            {"role": "user", "content": "What is malaria?"},
            {"role": "assistant", "content": "An infectious protozoan disease."},
        ]

        async def _run():
            return [
                tok
                async for tok in agent.stream_answer(
                    "What are the doses?",
                    "[Source 1: Malaria]\nArtemether-Lumefantrine",
                    history=history,
                    confidence="low",
                )
            ]

        tokens = asyncio.run(_run())
        self.assertEqual("".join(tokens), "Direct answer.")
        call = fake_client.models_api.calls[0]
        self.assertEqual(call["config"].system_instruction, agent.instructions)
        self.assertEqual(len(call["contents"]), 3)
        self.assertEqual(call["contents"][0].role, "user")
        self.assertEqual(call["contents"][1].role, "model")
        final_text = call["contents"][2].parts[0].text
        self.assertIn("<retrieved_guidelines>", final_text)
        self.assertIn("relevance is 'low'", final_text.lower())


class TestFastAPIEndpoints(unittest.TestCase):
    def setUp(self):
        init_db()
        self.client = TestClient(app_main.app)
        self.db = SessionLocal()
        self.email = "rag_test_user@example.com"
        existing = self.db.query(User).filter(User.email == self.email).first()
        if existing:
            self.db.delete(existing)
            self.db.commit()
        self.user = User(email=self.email, password_hash="unused")
        self.db.add(self.user)
        self.db.commit()
        self.db.refresh(self.user)
        self.token = "test-rag-token-123"
        self.db.add(AuthToken(user_id=self.user.id, token=self.token))
        self.chat = ChatConversation(user_id=self.user.id, title="RAG Test")
        self.db.add(self.chat)
        self.db.commit()
        self.db.refresh(self.chat)
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self):
        existing = self.db.query(User).filter(User.email == self.email).first()
        if existing:
            self.db.delete(existing)
            self.db.commit()
        self.db.close()

    def test_health_includes_rag_status(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "healthy")
        self.assertIn("rag", body)
        self.assertEqual(body["rag"]["chunks_loaded"], 270)

    def test_ask_returns_404_and_400_properly(self):
        r404 = self.client.post(
            "/chats/999999/ask", json={"message": "malaria"}, headers=self.headers
        )
        self.assertEqual(r404.status_code, 404)

        r400 = self.client.post(
            f"/chats/{self.chat.id}/ask", json={"message": "   "}, headers=self.headers
        )
        self.assertEqual(r400.status_code, 400)

    def test_ask_streams_once_and_uses_most_recent_history(self):
        # Seed 8 old messages so we verify the MOST RECENT 6 are passed (not oldest!)
        for i in range(8):
            role = "user" if i % 2 == 0 else "assistant"
            self.db.add(
                ChatMessage(chat_id=self.chat.id, role=role, content=f"msg_{i}")
            )
        self.db.commit()

        fake_client = FakeGenAIClient(["Chunk 1. ", "Chunk 2."])
        fake_agent = clinical_rag_agent.ClinicalRAGAgent(client=fake_client)

        with patch.object(app_main, "create_clinical_rag_agent", return_value=fake_agent), patch.object(
            rag_processing, "embed_text", side_effect=RuntimeError("offline")
        ):
            resp = self.client.post(
                f"/chats/{self.chat.id}/ask",
                json={"message": "What about treatment for malaria?"},
                headers=self.headers,
            )

        self.assertEqual(resp.status_code, 200)
        events = [
            line[6:].strip()
            for line in resp.text.splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(events[-1], "[DONE]")
        payloads = [json.loads(e) for e in events[:-1]]
        self.assertIn("sources", payloads[0])
        content_chunks = [p["content"] for p in payloads if "content" in p]
        message_frames = [p["message"] for p in payloads if "message" in p]
        self.assertEqual("".join(content_chunks), "Chunk 1. Chunk 2.")
        self.assertEqual(message_frames, [])

        # Confirm MOST RECENT 6 messages (msg_2..msg_7) were sent in chronological order
        sent_contents = fake_client.models_api.calls[0]["contents"]
        sent_texts = [c.parts[0].text for c in sent_contents[:-1]]
        self.assertEqual(sent_texts, [f"msg_{i}" for i in range(2, 8)])

    def test_ask_hides_internal_exception_details(self):
        with patch.object(
            app_main,
            "create_clinical_rag_agent",
            side_effect=RuntimeError("secret database connection string"),
        ):
            resp = self.client.post(
                f"/chats/{self.chat.id}/ask",
                json={"message": "What is malaria?"},
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json()["detail"], "Internal server error")
        self.assertNotIn("secret", resp.text)


if __name__ == "__main__":
    unittest.main()
