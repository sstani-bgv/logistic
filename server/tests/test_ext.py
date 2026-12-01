import asyncio

import pytest

import ati

TRUCK = {"city_id": 3611, "radius": 100, "body_mask": 0, "capacity": 20}


async def run_with_browser(answer):
    """ati.search в режиме расширения + «браузер», который забирает задание и отвечает."""
    ati.via_ext.set(True)

    async def browser():
        job = await ati.EXT_JOBS.get()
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
