"""The way from the armband to an action, as a log: EMG signal -> model -> recognised gesture
(-> the scene the robot hand plays, when run by main.py). On its own it runs Part 1 alone:

    python -m emg_thread                  the [emg] settings of Setup.ini
    python -m emg_thread --port demo      without an armband: a synthetic signal (no real gestures)
    python -m emg_thread --port "replay:<recorded session folder>"
                                          without an armband: a recording, played in a loop; a
                                          line then also tells the gesture the recording asked for (녹화)

Nothing is sent to the robot hand. Next to the classifier's own log lines (the port it tries,
why a signal is not usable, when it is usable, each newly recognised gesture) one line a
second (--interval) tells where the signal stands on its way to an action:

    12:40:01 ▁▁▃▇▅▂▁▁ | 주먹 82% 휴식 10% | → 주먹(6)

    bars      how lively each of the eight channels was over the last 0.2 s
    percent   the model's two most likely gestures for the newest decision
    arrow     the confirmed gesture and the action ID main.py would send for it ("-": none yet)

A replayed recording adds the gesture it asked for after the bars ("녹화 주먹"), and a signal
warning (a low sample rate, lost frames, a bad channel, a low battery) is added at the end.
In main.py the same line ends with the scene the robot hand is playing ("로봇 6", or "로봇 -"
while it plays none: not connected, waiting, or going home).
Gestures are told by their short names (gestures.SHORT): 휴식, 주먹, 펴기, 검지, and for the
wrist 위, 아래, 왼쪽, 오른쪽.
"""
from __future__ import annotations

import argparse
import logging
import math
import signal
import sys
import threading
import time

from . import gestures

log = logging.getLogger("EMG")
BARS = "▁▂▃▄▅▆▇█"
LEVEL_ROWS = 100            # 0.2 s of samples


def levels(recent) -> str:
    """One bar per channel from the spread of its last samples (n, 8). The band's 8-bit signal
    is small: in the recordings a resting channel spreads by about 1 count and a working one by
    2 to 5, so each bar step is a 1.4 times larger spread, starting at 0.4."""
    if len(recent) < 10:
        return "·" * 8
    return "".join(BARS[min(7, int(2 * math.log2(max(float(s), 0.4) / 0.4)))] for s in recent.std(axis=0))


class Monitor:
    """Watches an EmgClassifier and logs a line for its newest decision, at most one every
    `interval` seconds (0: every decision, ten a second). While the signal is not usable the
    classifier's own log lines say why, so nothing is added here. `playing` returns the ID of
    the scene the robot hand is playing, or -1 (robot_hand_control.get_current_action)."""

    def __init__(self, classifier, interval: float = 1.0, playing=None) -> None:
        from .classifier import ACTION_IDS           # here, not at the top: it needs numpy
        self.classifier, self.interval, self._ids = classifier, interval, ACTION_IDS
        self.playing = playing
        self.health = None
        self.confirmed: str | None = None
        self._next = 0.0
        classifier.on_health, classifier.on_decision = self._health, self._decision
        log.info("줄 형식: 채널 신호 | %s모델 상위 2개 | → 확정 동작(ID)%s",
                 "녹화 지시 | " if classifier.port.startswith("replay:") else "",
                 " | 로봇이 재생 중인 ID" if playing is not None else "")

    def _health(self, health, ok: bool) -> None:
        self.health = health
        if not ok:
            self.confirmed = None
            self._next = 0.0                         # the first decision after the signal is back is told at once

    def _decision(self, decision, confirmed: str | None) -> None:
        self.confirmed = confirmed
        now = time.monotonic()
        if self.health is not None and now >= self._next:
            self._next = now + self.interval
            log.info("%s", self.text(decision))

    def text(self, decision) -> str:
        h, link = self.health, self.classifier.link
        replay = link.replay
        parts = [levels(link.emg.last(LEVEL_ROWS))]
        prompt = replay.prompt() if replay is not None else None
        if prompt is not None:                       # a replayed recording knows which gesture was asked for
            parts.append("녹화 " + ("곧 " if prompt[0] == "ready" else "") + gestures.short(prompt[1]))
        names, proba = self.classifier.model.gestures, decision.proba
        ranked = sorted(range(len(names)), key=lambda i: -proba[i])[:2]
        parts.append(" ".join(f"{gestures.short(names[i])} {100 * proba[i]:.0f}%" for i in ranked))
        if self.confirmed is None:
            parts.append("→ -")
        else:
            parts.append(f"→ {gestures.short(self.confirmed)}({self._ids[self.confirmed]})")
        if self.playing is not None:
            scene = self.playing()
            parts.append("로봇 -" if scene == -1 else f"로봇 {scene}")
        parts += [i.text for i in h.issues]          # warnings: low rate, lost frames, a bad channel, battery
        return " | ".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m emg_thread", description=(
        "로봇손 없이 파트 1만 실행해 암밴드 연결부터 인식된 동작까지 터미널에 로그로 보여 줍니다."))
    parser.add_argument("--port", help="Setup.ini의 [emg] port 대신 쓸 값: auto, COM4, demo, replay:<폴더>")
    parser.add_argument("--model", help="Setup.ini의 [emg] model 대신 쓸 값: models/의 파일 이름 일부")
    parser.add_argument("--interval", type=float, default=1.0, metavar="초",
                        help="판정 줄을 찍는 간격 (기본 1초, 0이면 판정마다 = 초당 약 10줄)")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")     # a console that lacks a character must not stop the run
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    log.info("분류만 실행 (로봇손 전송 없음) · Ctrl+C 종료")

    from .emg_worker import load_classifier
    try:
        classifier = load_classifier(lambda action_id: None, port=args.port, model=args.model)
    except ImportError:
        return 1                                     # load_classifier has said which package is missing
    except (FileNotFoundError, ValueError) as exc:
        log.error("%s", exc)
        return 1
    Monitor(classifier, max(0.0, args.interval))

    stop = threading.Event()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda signum, frame: stop.set())
    classifier.run(stop)
    log.info("종료")
    return 0
