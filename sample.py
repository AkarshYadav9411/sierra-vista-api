"""Generate transient test input without storing any vendor rows."""

from secrets import token_hex


def sample(count=10):
    rows = []
    for i in range(count):
        label = token_hex(8)
        rows.append(
            dict(
                member_key=label,
                first_name=label,
                last_name=label,
                birth_year=1970 + i,
                phone="0" * 10,
                sex="X",
                care_manager="test",
                preferred_language="es",
                open_gaps=["CBP", "EED"],
                risk_level="High" if i < 3 else "Low",
                contact_prefs=dict(phone=True, sms=False, do_not_contact=i == 1),
            )
        )
    return [
        dict(
            snapshot_date="2026-01-01", page=1, page_size=25, total_pages=1, data=rows
        ),
        dict(
            data=[
                dict(
                    member_key=rows[0]["member_key"],
                    code="CBP",
                    service_date="2026-01-02",
                    received_date="2026-01-03",
                )
            ]
        ),
    ]
