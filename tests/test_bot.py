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


def res(key, n, partial=(), body_bad=()):
    r = Result(EXERCISES[key], "left", detected_ratio=1.0)
    r.reps = [Rep(i + 1, i * 10, 90.0, i + 1 not in partial, i + 1 not in body_bad) for i in range(n)]
    return r


def fake_msg(uid=1, name="Алибек", uniq="vid1", chat_type="private"):
    m = NS(from_user=NS(id=uid, full_name=name, is_bot=False), video=NS(file_unique_id=uniq, file_size=1000),
           document=None, caption=None, chat=NS(type=chat_type, id=uid, title=None, full_name=name), reply_text=AsyncMock(), message_id=1)
    return m


def fake_update(msg, args=None):
    return NS(message=msg, effective_user=msg.from_user, effective_chat=msg.chat), NS(args=args or [])


def setup():
    st = Stats(Path(tempfile.mkdtemp()) / "s.json", "aaaa", 5)
    bot.build_app("123456:" + "A" * 35, Path(tempfile.mkdtemp()), Path("."), st, {})
    return st


def test_format():
    txt = bot.format_results([res("pushup", 10), res("squat", 20, partial=(2, 5))])
    print(txt)
    assert txt.startswith("Отжимание: 10\nПриседание: 20"), txt
    assert "Приседание: неполная амплитуда, повторы № 2, 5" in txt
    zero = res("squat", 0); zero.angle_min, zero.angle_max = 120.0, 170.0
    assert "Повторов не засчитано" in bot.format_results([res("pushup", 0), zero])


async def scenario():
    st = setup()
    m = fake_msg()
    first = bot.record_stats(m, [res("pushup", 10), res("squat", 20)])
    print(first)
    assert "Сегодня: отжиманий 10, приседаний 20 (всего 30)" in first and "рекорд" not in first
    assert "уже засчитано" in bot.record_stats(m, [res("pushup", 10)]), "повторное видео не должно учитываться"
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
    # в группе чужие ролики без подписи игнорируются
    grp = fake_msg(chat_type="group"); grp.chat.id = -5; u, c = fake_update(grp)
    bot.analyze_video = AsyncMock(); await bot.on_video(u, c)
    bot.analyze_video.assert_not_called()
    grp.caption = "мои отжимания"; await bot.on_video(u, c)
    bot.analyze_video.assert_called_once()
    # регистрация имени и чата
    new = fake_msg(uid=7, name="Дана"); u, c = fake_update(new); await bot.register(u, c)
    assert st.name(7) == "Дана" and 7 in st.report_chats()


async def post_init_scenario():
    """Запуск фоновых задач бота (синхронизация, рассылка) на поддельном Bot."""
    from unittest.mock import PropertyMock, patch
    from telegram.ext import Application
    st = Stats(None, "aaaa", 5)
    app = bot.build_app("123456:" + "A" * 35, Path(tempfile.mkdtemp()), Path("."), st, {"storage_chat_id": -100777})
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
    test_format(); asyncio.run(scenario()); asyncio.run(post_init_scenario()); print("BOT OK")
