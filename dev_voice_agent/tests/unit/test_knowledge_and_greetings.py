"""Tests for .env greeting config, multi-format document KB + OCR, RAG retrieval, and inventory tools."""

from __future__ import annotations

import io
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.dev_routes import create_dev_app
from app.config import Settings
from app.conversation.state import CallState
from app.knowledge.service import KnowledgeBaseService
from app.providers.local_knowledge_crm import LocalKnowledgeCRMProvider
from app.tools.crm_tools import CRMToolkit


def _settings(tmp_path: Path, **overrides) -> Settings:
    defaults = {
        "APP_ENV": "testing",
        "API_BEARER_TOKEN": "dev_test_token_1234567890",
        "CRM_PROVIDER": "local",
        "KNOWLEDGE_STORAGE_DIR": str(tmp_path / "kb"),
        "KNOWLEDGE_CHUNK_SIZE": 300,
        "KNOWLEDGE_CHUNK_OVERLAP": 40,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def test_env_greeting_and_campaign_overrides_with_safe_fallback(tmp_path: Path) -> None:
    cfg_default = _settings(tmp_path)
    enabled, lang, tts_lang, text = cfg_default.resolve_greeting()
    assert enabled is True
    assert lang == "te"
    assert tts_lang == "te-IN"
    assert "నమస్తే అండి! స్వర్గసీమకు స్వాగతం." in text

    _, _, _, vib_text = cfg_default.resolve_greeting("vibhava")
    assert "విభవ" in vib_text

    _, _, _, tb_text = cfg_default.resolve_greeting("thota_bangla")
    assert "తోట బంగ్లా" in tb_text

    # Empty GREETING_TEXT falls back safely
    cfg_blank = _settings(tmp_path, GREETING_TEXT="   ")
    _, _, _, fb_text = cfg_blank.resolve_greeting()
    assert "స్వర్గసీమకు స్వాగతం" in fb_text

    cfg_off = _settings(tmp_path, GREETING_ENABLED=False)
    off_enabled, _, _, off_text = cfg_off.resolve_greeting()
    assert off_enabled is False
    assert off_text == ""


def _make_text_pdf_bytes(text: str) -> bytes:
    """Construct a valid minimal single-page PDF containing extractable Helvetica text."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1", errors="replace")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


async def test_document_parsers_ocr_versioning_and_conflict_detection(tmp_path: Path) -> None:
    import docx
    import openpyxl
    from pypdf import PdfWriter

    cfg = _settings(tmp_path)
    kb = KnowledgeBaseService(
        cfg,
        ocr_fn=lambda img: "Scanned OCR Brochure: Vibhava distance from RRR is 5 minutes and NH-44 is 10 minutes.",
    )

    # 1. Text PDF
    pdf_bytes = _make_text_pdf_bytes(
        "Vibhava Brochure: Total 81 acres, 999 plots, MUDA approved layout. Price reference Rs 14000 per sq yard."
    )

    d1 = await kb.upload_and_index(filename="vibhava_brochure.pdf", content=pdf_bytes)
    assert d1.status == "indexed"
    assert d1.project_name == "Vibhava"
    assert d1.ocr_used is False
    assert d1.chunk_count >= 1

    # 2. Scanned image-only PDF -> triggers OCR fallback
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    scan_buf = io.BytesIO()
    writer.write(scan_buf)
    d_scan = await kb.upload_and_index(
        filename="vibhava_scanned_map.pdf",
        content=scan_buf.getvalue(),
        project_name="Vibhava",
    )
    assert d_scan.status == "indexed"
    assert d_scan.ocr_used is True

    # 3. DOCX
    docx_buf = io.BytesIO()
    d_word = docx.Document()
    d_word.add_paragraph("Thota Bangla has 445 sq yards South-facing plot and 800 SFT 1 BHK farmhouse.")
    d_word.save(docx_buf)
    d2 = await kb.upload_and_index(filename="thota_bangla.docx", content=docx_buf.getvalue())
    assert d2.status == "indexed" and d2.project_name == "Thota Bangla"

    # 4. XLSX
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Pricing"
    ws.append(["Project", "Rate", "Note"])
    ws.append(["Vibhava", "Rs 16500 per sq yard", "Indicative base sheet"])
    xlsx_buf = io.BytesIO()
    wb.save(xlsx_buf)
    wb.close()
    d3 = await kb.upload_and_index(filename="vibhava_pricing.xlsx", content=xlsx_buf.getvalue())
    assert d3.status == "indexed"

    # 5. CSV
    csv_bytes = b"Project,Facility\nVibhava,7 theme parks and Selayerlu natural water stream\n"
    d4 = await kb.upload_and_index(filename="amenities.csv", content=csv_bytes)
    assert d4.status == "indexed"

    # Search with conflict detection (Rs 14000 vs Rs 16500 across two docs)
    q_res = kb.query("Vibhava price per sq yard Rs", project_name="Vibhava", use_semantic=False)
    assert len(q_res.hits) >= 2
    assert q_res.has_conflict is True
    assert q_res.conflict_note is not None

    # Deactivate hides doc; reprocess increments version
    await kb.set_document_active(d3.document_id, False)
    q_after_off = kb.query("16500 indicative base", project_name="Vibhava", use_semantic=False)
    assert all(h.document_id != d3.document_id for h in q_after_off.hits)

    re_d1 = await kb.reprocess_document(d1.document_id)
    assert re_d1.version == 2
    assert re_d1.status == "indexed"

    assert await kb.delete_document(d4.document_id) is True


async def test_knowledge_http_endpoints_and_crm_inventory_tools(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    kb = KnowledgeBaseService(cfg)
    app = create_dev_app(settings=cfg, knowledge_service=kb)
    headers = {"Authorization": f"Bearer {cfg.API_BEARER_TOKEN.get_secret_value()}"}

    with TestClient(app) as client:
        # Unauthenticated rejected
        assert client.get("/api/knowledge/documents").status_code == 401

        # Upload markdown knowledge doc
        up = client.post(
            "/api/knowledge/upload",
            headers=headers,
            files={"file": ("vibhava_faq.md", b"# Vibhava FAQ\nMinimum construction area is 500 SFT. ICICI loan on slab houses.", "text/markdown")},
            data={"project_name": "Vibhava", "category": "faq"},
        )
        assert up.status_code == 200
        doc_id = up.json()["document"]["document_id"]

        listed = client.get("/api/knowledge/documents", headers=headers)
        assert listed.status_code == 200 and listed.json()["total"] == 1

        detail = client.get(f"/api/knowledge/documents/{doc_id}", headers=headers)
        assert detail.status_code == 200 and len(detail.json()["chunks"]) >= 1

        searched = client.get("/api/knowledge/search?q=500%20SFT%20ICICI", headers=headers)
        assert searched.status_code == 200 and len(searched.json()["hits"]) >= 1

        tog = client.post(f"/api/knowledge/documents/{doc_id}/toggle", headers=headers, json={"active": False})
        assert tog.status_code == 200 and tog.json()["document"]["active"] is False

        rep = client.post(f"/api/knowledge/documents/{doc_id}/reprocess", headers=headers)
        assert rep.status_code == 200 and rep.json()["document"]["version"] == 2

        dele = client.delete(f"/api/knowledge/documents/{doc_id}", headers=headers)
        assert dele.status_code == 200 and dele.json()["deleted"] is True

    # Test CRMToolkit inventory + RAG tools
    await kb.upload_and_index(
        filename="vibhava_info.txt",
        content=b"Vibhava is located 5 minutes from RRR and 10 minutes from NH-44.",
        project_name="Vibhava",
    )
    crm = LocalKnowledgeCRMProvider(cfg)
    state = CallState(call_id="call-kb-tools", caller_phone="+919876543210")
    toolkit = CRMToolkit(settings=cfg, state=state, crm_provider=crm, knowledge_service=kb)

    kb_tool_res = await toolkit.search_knowledge_base({"query": "distance from RRR"})
    assert kb_tool_res["ok"] is True
    assert len(kb_tool_res["hits"]) >= 1

    # Inventory search tools remain honest when live CRM inventory is unavailable
    size_res = await toolkit.search_by_plot_size({"plot_size": "300 sq yards", "facing": "East"})
    assert size_res["ok"] is False
    assert size_res["live_inventory_verified"] is False
    assert size_res["plots"] == []

    loc_res = await toolkit.search_by_location({"location": "Shadnagar"})
    assert loc_res["ok"] is True
    assert len(loc_res["properties"]) >= 1
