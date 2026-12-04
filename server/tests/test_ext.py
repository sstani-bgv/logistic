import asyncio

import pytest

import ati

TRUCK = {"city_id": 3611, "radius": 100, "body_mask": 0, "capacity": 20}


async def run_with_browser(answer):
    ati.via_ext.set(True)
    ati.ext_user.set(7)

    async def browser():
        job = await ati.EXT_JOBS[7].get()
        assert ati.EXT_JOBS[8].empty()
        assert job["body"]["page"] == 2 and job["body"]["filter"]["from"]["id"] == 3611
        ati.ext_answer(job["id"], answer)

    task = asyncio.create_task(browser())
    try:
        return await ati.search(TRUCK, 2)
    finally:
        await task


def test_search_goes_through_browser():
    loads, total = asyncio.run(run_with_browser({"data": {"loads": [{"id": "a"}], "totalItems": 31, "isUserAuthorized": True}}))
    assert total == 31 and loads == [{"id": "a", "publicOnly": False}]


def test_browser_not_logged_in():
    with pytest.raises(ati.ATIWebAuthRequired):
        asyncio.run(run_with_browser({"data": {"loads": [], "isUserAuthorized": False}}))


def test_browser_error():
    with pytest.raises(ati.ATIWebError, match="вкладка"):
        asyncio.run(run_with_browser({"error": "вкладка АТИ не ответила"}))


def test_search_errors_seen_only_by_their_user():
    import contextvars
    import auth
    import main

    def check():
        auth.CURRENT.set({"id": 7})
        main.use_ext()
        main.mark("ati_search", False, "Браузер не ответил")
        main.log("общая новость")
        assert main.mine(main.LOG[1]) and main.mine(main.HEALTH["ati_search"]) and main.mine(main.LOG[0])
        auth.CURRENT.set({"id": 8})
        assert not main.mine(main.LOG[1]) and not main.mine(main.HEALTH["ati_search"]) and main.mine(main.LOG[0])
    try:
        contextvars.copy_context().run(check)
    finally:
        main.HEALTH["ati_search"] = {"ok": None, "err": "", "ts": 0.0}
        del main.LOG[:2]
