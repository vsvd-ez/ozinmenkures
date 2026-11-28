import time
"""Проверка сообщений бота на поддельных объектах Telegram (без сети)."""
import asyncio, sys, tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot
from analyzer import EXERCISES, Rep, Result
from stats import Stats

REAL_ANALYZE = bot.analyze_video  # другие тесты подменяют его заглушкой


def res(key, n, partial=(), body_bad=()):
    r = Result(EXERCISES[key], "left", detected_ratio=1.0)
    r.reps = [Rep(i + 1, i * 10, 90.0, i + 1 not in partial, i + 1 not in body_bad) for i in range(n)]
    return r


def fake_msg(uid=1, name="Алибек", uniq="vid1", chat_type="private", size=None):
    m = NS(from_user=NS(id=uid, full_name=name, is_bot=False), video=NS(file_unique_id=uniq, file_size=size or 1000 + sum(map(ord, uniq)), duration=12, width=720, height=1280),
           document=None, caption=None, chat=NS(type=chat_type, id=uid, title=None, full_name=name), reply_text=AsyncMock(), message_id=1)
    return m


def fake_update(msg, args=None):
    return NS(message=msg, effective_user=msg.from_user, effective_chat=msg.chat), NS(args=args or [])


def setup():
    st = Stats(Path(tempfile.mkdtemp()) / "s.json", "aaaa", 5)
    bot.build_app("123456:" + "A" * 35, Path(tempfile.mkdtemp()), Path("."), st, {"language": "ru"})
    return st


def test_format():
    assert bot.format_results([res("pushup", 10), res("squat", 12)]) == "10 Отжиманий\n12 Приседаний"
    assert bot.format_results([res("pushup", 0), res("squat", 21)]) == "21 Приседание"
    assert bot.format_results([res("pushup", 3), res("squat", 0)]) == "3 Отжимания"
    assert bot.format_results([res("pushup", 11)]) == "11 Отжиманий"
    assert bot.format_results([res("pushup", 5), res("squat", 6, partial=(2, 5))]) == \
        "5 Отжиманий\n6 Приседаний\n⚠️ Приседание: не до конца, №2, 5"
    pb = res("pushup", 4); pb.reps[2].body_ok = False
    assert bot.format_results([pb]).endswith("⚠️ Отжимание: тело не по прямой, №3"), bot.format_results([pb])
    r = res("squat", 4); r.approx = True
    assert bot.format_results([res("pushup", 0), r]).startswith("4 Приседания\nℹ️")
    zero = res("squat", 0)
    txt = bot.format_results([res("pushup", 0), zero])
    assert "Повторов не засчитано" in txt and len(txt.splitlines()) == 1


async def scenario():
    st = setup()
    m = fake_msg()
    first = bot.record_stats(m, [res("pushup", 10), res("squat", 20)])
    print(first)
    assert "Сегодня: отжиманий 10, приседаний 20 (всего 30)" in first and "рекорд" not in first
    assert "уже присылали" in bot.record_stats(m, [res("pushup", 10)]), "повторное видео не должно учитываться"
    assert st.total(1) == 30
    second = bot.record_stats(fake_msg(uniq="vid2"), [res("pushup", 25)])
    assert "Новый личный рекорд подхода: отжиманий 25" in second, second
    # команды
    for cmd, args in ((bot.cmd_goal, ["50"]), (bot.cmd_me, []), (bot.cmd_top, []), (bot.cmd_mute, []), (bot.cmd_unmute, [])):
        msg = fake_msg(); u, c = fake_update(msg, args); await cmd(u, c)
        sent = msg.reply_text.call_args[0][0]; print(f"{cmd.__name__}: {sent.splitlines()[0]}")
    assert st.goal(1) == 50
    # /storage: приватный чат отказывает, группа настраивается владельцем
    msg = fake_msg(); u, c = fake_update(msg); await bot.cmd_storage(u, c)
    assert "приватную группу" in msg.reply_text.call_args[0][0]
    bot.SYNCER.publish_pointer = AsyncMock(); bot.SYNCER.sync = AsyncMock()
    g = fake_msg(chat_type="supergroup"); g.chat.id = -100123; u, c = fake_update(g)
    await bot.cmd_storage(u, c)
    assert st.owner() == 1 and bot.SYNCER.chat_id == -100123 and "Готово" in g.reply_text.call_args[0][0]
    stranger = fake_msg(uid=99, chat_type="supergroup"); stranger.chat.id = -100999; u, c = fake_update(stranger)
    await bot.cmd_storage(u, c)
    assert "только владелец" in stranger.reply_text.call_args[0][0] and bot.SYNCER.chat_id == -100123
    # в группе видео разбирается и без подписи
    grp = fake_msg(chat_type="group"); grp.chat.id = -5; u, c = fake_update(grp)
    bot.analyze_video = AsyncMock(); await bot.on_video(u, c)
    bot.analyze_video.assert_called_once_with(grp, None)
    # регистрация имени и чата
    new = fake_msg(uid=7, name="Дана"); u, c = fake_update(new); await bot.register(u, c)
    assert st.name(7) == "Дана" and 7 in st.report_chats()


async def video_flow():
    """Обычное видео: только текст и кнопка. Ролик с разметкой: только по запросу."""
    from unittest.mock import patch
    bot.analyze_video = REAL_ANALYZE
    st = setup()
    def fake_process(path, forced, out, model, progress=None):
        if out is not None:
            Path(out).write_bytes(b"video")
        return [res("pushup", 3), res("squat", 0)]
    def make(uniq="v9", size=None):
        m = fake_msg(uniq=uniq, size=size)
        m.video.get_file = AsyncMock(return_value=NS(download_to_drive=AsyncMock()))
        m.reply_video = AsyncMock(); m.reply_text = AsyncMock(return_value=NS(delete=AsyncMock()))
        return m
    with patch.object(bot, "process_video", side_effect=fake_process) as pv, \
         patch.object(bot, "ensure_model", return_value=Path("m")):
        m = make()
        await bot.analyze_video(m, None)
        assert not m.reply_video.called, "видео с разметкой не должно отправляться само"
        assert pv.call_args[0][2] is None, "ролик не должен даже рендериться"
        last = m.reply_text.call_args
        assert last[0][0] == "👤 Алибек\n3 Отжимания" and last[1]["reply_markup"] is not None
        assert st.total(1) == 3
        # то же видео второй раз: отклоняется сразу, без анализа
        calls = pv.call_count
        again = make(); await bot.analyze_video(again, None)
        assert pv.call_count == calls and "уже присылали" in again.reply_text.call_args[0][0]
        # тот же ролик, загруженный заново (другой file_unique_id, те же длительность, размер и разрешение)
        reup = make(uniq="другой-номер", size=again.video.file_size); await bot.analyze_video(reup, None)
        assert pv.call_count == calls and "уже присылали" in reup.reply_text.call_args[0][0]
        assert st.total(1) == 3
        # видео без повторов не «сгорает»: его можно прислать заново
        # по запросу
        m2 = make()
        await bot.send_marked_video(m2, None)
        assert m2.reply_video.called and pv.call_args[0][2] is not None
        assert st.total(1) == 3, "запрос видео не должен добавлять повторы"
        # /video без ответа на видео
        cmd = fake_msg(); cmd.reply_to_message = None; u, c = fake_update(cmd)
        await bot.cmd_video(u, c)
        assert "ответом на видео" in cmd.reply_text.call_args[0][0]
        cmd2 = fake_msg(); cmd2.reply_to_message = m2; u, c = fake_update(cmd2)
        m2.reply_video.reset_mock(); await bot.cmd_video(u, c)
        assert m2.reply_video.called


async def status_flow():
    """/status: читается без ошибок, показывает связь, видео и другие компьютеры."""
    st = setup()
    bot.HEALTH.update(online=True, last_ok=time.time(), last_update=time.time() - 120, videos=3, failed=1, last_error="10:00 Oops")
    bot.BUILD = 9
    st.data["hosts"]["bbbb"] = [time.time() - 3 * 3600, {"name": "OFFICE-PC", "build": 8}]
    st.heartbeat("HOME-PC", 9)
    m = fake_msg(); u, c = fake_update(m); await bot.cmd_status(u, c)
    txt = m.reply_text.call_args[0][0]
    print(txt)
    assert "работает ✅" in txt and "принято 3, с ошибкой 1" in txt and "Oops" in txt
    assert "OFFICE-PC, сборка 8: не отвечает" in txt and "(этот)" in txt
    bot.HEALTH["online"] = False
    assert "НЕТ связи" in bot.status_text()
    assert bot.ago(1000, 1030) == "30 с назад" and bot.duration(3700) == "1 ч 1 мин"
    bot.HEALTH.update(online=None, videos=0, failed=0, last_error=None)


async def health_flow():
    """Связь: одиночный сбой не красит значок, три подряд красят, успех возвращает."""
    setup()
    bot.HEALTH.update(online=None, fails=0, net_error=None)

    class FakeBot:
        def __init__(self): self.fail = True
        async def get_me(self):
            if self.fail:
                raise OSError("нет сети")

    fb = FakeBot()
    real_sleep = asyncio.sleep
    steps = []

    async def fast_sleep(t):
        steps.append(bot.HEALTH["online"])
        if len(steps) >= 6:
            raise asyncio.CancelledError
        if len(steps) == 4:
            fb.fail = False
        await real_sleep(0)
    bot.asyncio.sleep = fast_sleep
    try:
        await bot.health_loop(fb)
    except asyncio.CancelledError:
        pass
    finally:
        bot.asyncio.sleep = real_sleep
    print("health:", steps)
    assert steps[1] is None and steps[2] is None and steps[3] is False and steps[-1] is True, steps
    bot.HEALTH.update(online=None, fails=0, net_error=None)


async def kazakh_flow():
    """Казахский: все ответы по-казахски, но Отжимания и Приседания остаются русскими."""
    import i18n
    setup()
    i18n.set_lang("kk")
    try:
        assert bot.format_results([res("pushup", 10), res("squat", 12)]) == "10 Отжиманий\n12 Приседаний"
        assert "Қайталау есептелмеді" in bot.format_results([res("pushup", 0), res("squat", 0)])
        m = fake_msg(); u, c = fake_update(m); await bot.start(u, c)
        assert "Сәлем" in m.reply_text.call_args[0][0]
        for cmd, args in ((bot.cmd_goal, ["50"]), (bot.cmd_me, []), (bot.cmd_top, []), (bot.cmd_mute, []), (bot.cmd_status, [])):
            m = fake_msg(); u, c = fake_update(m, args); await cmd(u, c)
            txt = m.reply_text.call_args[0][0]
            assert not any(w in txt for w in ("Сегодня", "Цель", "Всего", "работает ✅")), (cmd.__name__, txt)
            print("kk", cmd.__name__, "|", txt.splitlines()[0])
        assert "бұрын жіберілген" in bot.duplicate_text(time.time())
        assert bot.ago(1000, 1000 + 7200) == "2 сағ бұрын" and bot.duration(3700) == "1 сағ 1 мин"
        assert i18n.dyn("Не удалось открыть видео. Попробуйте отправить другой файл (mp4/mov).").startswith("Бейнені")
        import report
        assert report.human_date("2026-11-28") == "28 қараша" and report.reps_word(5) == "5 қайталау"
    finally:
        i18n.set_lang("ru")


async def offline_flow():
    """Видео, присланное, пока бот был выключен, засчитывается в день отправки, а не в день обработки."""
    from datetime import datetime, timedelta, timezone
    st = setup()
    old = fake_msg(uniq="late1")
    old.date = datetime.now(timezone.utc) - timedelta(days=1)
    bot.record_stats(old, [res("squat", 7)])
    yesterday = st.today(old.date.timestamp())
    assert st.day_totals(yesterday).get(1) == {"squat": 7} and not st.day_totals(st.today()).get(1)


async def guide_flow():
    """/guide и /start присылают одну картинку на языке бота."""
    import i18n
    setup()
    for lang in ("kk", "ru"):
        i18n.set_lang(lang)
        m = fake_msg(); m.reply_photo = AsyncMock(); u, c = fake_update(m)
        await bot.cmd_guide(u, c)
        assert m.reply_photo.await_count == 1, lang
        assert (bot.ASSETS / f"guide_{lang}.png").stat().st_size > 50_000
        m2 = fake_msg(); m2.reply_photo = AsyncMock(); u, c = fake_update(m2)
        await bot.start(u, c)
        assert m2.reply_photo.await_count == 1 and "/guide" in m2.reply_text.call_args[0][0]
    i18n.set_lang("ru")


async def update_flow():
    """/update: владелец обновляет, чужой получает отказ, «последняя версия» ничего не перезапускает."""
    st = setup()
    applied = []
    bot.UPDATE_HOOK = lambda: ("Найдена новая версия: сборка 9.", lambda: applied.append(1))
    m = fake_msg(); u, c = fake_update(m); await bot.cmd_update(u, c)
    texts = [x[0][0] for x in m.reply_text.call_args_list]
    assert applied == [1] and any("Перезапускаюсь" in x for x in texts), texts
    bot.UPDATE_HOOK = lambda: ("Установлена последняя версия (сборка 9).", None)
    m = fake_msg(); u, c = fake_update(m); await bot.cmd_update(u, c)
    assert applied == [1] and "последняя версия" in m.reply_text.call_args[0][0]
    st.claim_owner(5)
    m = fake_msg(uid=1); u, c = fake_update(m); await bot.cmd_update(u, c)
    assert "только владелец" in m.reply_text.call_args[0][0] and applied == [1]


async def post_init_scenario():
    """Запуск фоновых задач бота (синхронизация, рассылка) на поддельном Bot."""
    from unittest.mock import PropertyMock, patch
    from telegram.ext import Application
    st = Stats(None, "aaaa", 5)
    app = bot.build_app("123456:" + "A" * 35, Path(tempfile.mkdtemp()), Path("."), st, {"storage_chat_id": -100777, "language": "ru"})
    fake = NS(get_my_name=AsyncMock(return_value=NS(name="x")), set_my_name=AsyncMock(), set_my_commands=AsyncMock(),
              get_my_short_description=AsyncMock(return_value=NS(short_description="")),
              get_chat=AsyncMock(return_value=NS(pinned_message=None)), send_document=AsyncMock(
                  return_value=NS(message_id=5)), pin_chat_message=AsyncMock(), send_message=AsyncMock())
    with patch.object(Application, "bot", new_callable=PropertyMock, return_value=fake):
        await app.post_init(app)
        await asyncio.sleep(3)  # SYNCER.run делает первую синхронизацию через 2 секунды
    fake.set_my_name.assert_called_once_with("Ozinmen Kures")
    assert fake.set_my_commands.called
    assert fake.send_document.called, "новая база должна опубликоваться в чат-хранилище"
    assert bot.SYNCER.chat_id == -100777
    await app.post_shutdown(app)


if __name__ == "__main__":
    test_format(); asyncio.run(scenario()); asyncio.run(video_flow()); asyncio.run(health_flow()); asyncio.run(kazakh_flow()); asyncio.run(offline_flow()); asyncio.run(guide_flow()); asyncio.run(update_flow()); asyncio.run(status_flow()); asyncio.run(post_init_scenario()); print("BOT OK")
