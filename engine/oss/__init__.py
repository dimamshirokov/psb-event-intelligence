"""Адаптеры сторонних открытых библиотек (newsworker, Trafilatura, River, BERTrend).

Каждый адаптер — необязательная зависимость: без установленной библиотеки движок работает на
собственном коде (fallback), а адаптер сообщает `available() == False` и причину. Версии и лицензии —
docs/oss-integrations.md, зависимости — requirements-oss.txt (ставятся только в виртуальное окружение проекта)."""


def versions() -> dict:
    """Фактически установленные версии библиотек (для provenance и отчётов)."""
    from importlib import metadata

    out = {}
    for name in ("newsworker", "trafilatura", "river", "bertrend"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out
