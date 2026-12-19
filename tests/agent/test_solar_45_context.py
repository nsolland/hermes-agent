from agent.model_metadata import get_model_context_length

NOUS_BASE = "https://inference-api.nousresearch.com/v1"

def test_solar_mini_ids_resolve_on_nous():
    # Observed on Nous: the current solar-mini generation and the legacy
    # solar-mini-250422 have different capacity; the newer family wins the
    # solar- catch-all, while the dated legacy ID keeps its 32K value.
    assert get_model_context_length("solar-mini-4-5:free", provider="nous", base_url=NOUS_BASE) == 524288
    assert get_model_context_length("upstage/solar-mini-4-5:free", provider="nous", base_url=NOUS_BASE) == 524288
    assert get_model_context_length("solar-mini", provider="nous", base_url=NOUS_BASE) == 32768
    assert get_model_context_length("solar-mini-250422", provider="nous", base_url=NOUS_BASE) == 32768
