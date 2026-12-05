"""Подготовка загрузчика Снежной не должна сама импортировать участников."""

import asyncio

from src.krasmarafon.routers import admin


def test_snow7_activation_does_not_start_loader(monkeypatch):
    assert admin._loader_autostart_enabled("girlseven_7km") is True
    calls = []
    monkeypatch.setattr(admin.settings, "EVENTS", {"snow7": object()})
    monkeypatch.setattr(admin.settings, "CURRENT_EVENT", "night_run")
    monkeypatch.setattr(admin, "_loader_for_event", lambda code: "snow7_7km" if code == "snow7" else None)
    monkeypatch.setattr(admin, "_systemctl", lambda action, name: (calls.append((action, name)) or True, ""))
    monkeypatch.setattr(admin, "set_active_event_override", lambda code: None)
    monkeypatch.setattr(admin, "_reload_settings", lambda: None)

    result = asyncio.run(admin.activate_event("snow7", user="test"))

    assert result["loader_name"] == "snow7_7km"
    assert result["loader_started"] is False
    assert calls == []
