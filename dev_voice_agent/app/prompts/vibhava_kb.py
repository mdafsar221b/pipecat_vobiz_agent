"""Structured loader and query helper for approved Vibhava & Swargaseema knowledge."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

PROMPTS_DIR = Path(__file__).resolve().parent


@lru_cache(maxsize=2)
def load_vibhava_knowledge(path: str | Path | None = None) -> dict[str, Any]:
    """Load the approved Vibhava YAML knowledge base."""
    kb_path = Path(path) if path else (PROMPTS_DIR / "ananya_vibhava_knowledge.yaml")
    return yaml.safe_load(kb_path.read_text(encoding="utf-8")) or {}


def get_vibhava_topic_snippet(topic: str) -> str:
    """Return a concise grounded fact snippet for a given caller intent/topic."""
    kb = load_vibhava_knowledge()
    vib = kb.get("vibhava_venture") or {}
    const = kb.get("construction_and_thota_bangla") or {}
    co = kb.get("company") or {}

    mapping: dict[str, str] = {
        "vibhava_concept_enquiry": (
            f"Vibhava follows '{vib.get('tagline', 'Breathing Is My Birth Right')}': "
            f"{vib.get('concept', '33% plots and 67% green spaces')}. "
            f"Master plan spans {(vib.get('master_plan') or {}).get('total_acres', 81)} acres "
            f"with {(vib.get('master_plan') or {}).get('total_plots', 999)} Vaastu plots."
        ),
        "location_distance_enquiry": " ; ".join(vib.get("connectivity") or []),
        "amenities_enquiry": (
            f"{(vib.get('parks_and_amenities') or {}).get('parks_acres', 8)} acres parks across "
            f"{(vib.get('parks_and_amenities') or {}).get('theme_parks_count', 7)} theme parks, plus "
            f"{(vib.get('master_plan') or {}).get('natural_feature', 'Selayerlu natural water stream')}."
        ),
        "resort_access_enquiry": (
            f"{(vib.get('clubhouse_and_resort') or {}).get('access_policy', '')} "
            f"{(vib.get('clubhouse_and_resort') or {}).get('community_rules', '')}"
        ).strip(),
        "loan_financing_enquiry": (
            "ICICI Bank offers up to 75% loan ONLY on constructed slab houses (not on open plots). "
            "Requires 750+ CIBIL, minimum Rs 50,000 monthly take-home salary, and 3 years IT returns for business."
        ),
        "maintenance_enquiry": (vib.get("maintenance") or {}).get("policy", "Lifetime free maintenance."),
        "construction_enquiry": (
            f"Vibhava construction takes ~{const.get('vibhava_construction_duration', '6 months')}; "
            f"adjacent Ameya offers 1-month construction (~Rs 42 Lakhs). "
            "Rates: Slab Rs 4,900/SFT, Pankullu Rs 4,400/SFT. Minimum 500 SFT strictly."
        ),
        "thota_bangla_enquiry": (
            "Thota Bangla is 445 sq yards South-facing with an 800 SFT 1 BHK farmhouse, "
            "open veranda with granite swing, Toto/Jaquar fittings, Polycab wiring, and solar fencing."
        ),
        "project_overview": (
            f"{co.get('name', 'Swargaseema')} (est. {co.get('established', 2017)}, "
            f"{co.get('satisfied_customers', '2,000+')} customers). Vibhava is an 81-acre venture "
            "5 min from RRR & 10 min from NH-44 with 999 plots, 67% green spaces, 7 theme parks, "
            "3-acre owners-only resort, and lifetime free maintenance."
        ),
    }
    return mapping.get(topic, "")
