import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from core.dashboard import dashboard_callback
from core.models import OTPVerification, User

pytestmark = pytest.mark.django_db


def test_dashboard_groups_local_days_and_keeps_rolling_week(users, django_assert_max_num_queries):
    now = datetime(2026, 1, 7, 12, tzinfo=UTC)
    # The rolling week includes this signup, but the calendar chart starts on Jan 1.
    User.objects.filter(pk=users[0].pk).update(date_joined=now - timedelta(days=7))
    User.objects.filter(pk=users[1].pk).update(date_joined=now - timedelta(days=8))
    User.objects.filter(pk=users[2].pk).update(date_joined=datetime(2025, 12, 31, 19, tzinfo=UTC))
    for hour in [18, 19, 20]:
        otp = OTPVerification.objects.create(phone=users[0].phone, code='123456', expires_at=now)
        OTPVerification.objects.filter(pk=otp.pk).update(created_at=datetime(2026, 1, 6, hour, tzinfo=UTC))

    with timezone.override('Asia/Tashkent'), patch('core.dashboard.timezone.now', return_value=now):
        with django_assert_max_num_queries(7):
            result = dashboard_callback(None, {})

    chart = json.loads(result['chart_data'])
    assert chart['labels'] == ['01.01', '02.01', '03.01', '04.01', '05.01', '06.01', '07.01']
    assert chart['datasets'][0]['data'] == [1, 0, 0, 0, 0, 0, 0]
    assert chart['datasets'][1]['data'] == [0, 0, 0, 0, 0, 1, 2]
    assert result['kpis'][0]['value'] == '3'
    assert str(result['kpis'][0]['footer']).startswith('+2 ')
    assert result['kpis'][1]['value'] == '2'


def test_empty_dashboard_keeps_demo_kpis_separate_from_chart():
    result = dashboard_callback(None, {})
    assert [kpi['value'] for kpi in result['kpis']] == ['1 284', '312', '968', '23']
    signups, otps = json.loads(result['chart_data'])['datasets']
    assert signups['data'][-1] == 27
    assert otps['data'][-1] == 130
