import queue
import json
import ctypes
from copy import copy, deepcopy
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from live_skin_control import LIVE_BUDGETS, SYNC_BUDGET, TIMER_ATTEMPT_BUDGET, make_detector, execute_live
import tkinter as tk

from app_paths import (DEFAULT_CONFIG, RESOURCE_ROOT, TIMER_SCOPES, hud_change_delay_ms,
                       user_file, names_file, load_config, layout_dir, timer_seconds)
from tkinter import ttk, filedialog, messagebox

from skin_settings import SkinSettingsWindow
from skin_database import SkinDatabase, DISABLED, skin_parent
from skin_manager import SkinManager
from skin_scope import SCOPE_LABELS
from game_detector import GameDetector
from hotkey_manager import ALT_NAVIGATION_KEYS, HotkeyManager
from reload_input import (send_f10, send_switch_key, WindowsKeyboard, ModifierGate,
                          PACKAGE_MODIFIERS, RELOAD_SETTLE_SECONDS, RELOAD_HOLD_SECONDS, alt_deferrable)
from live_skin_control import window_matches
from overlay_model import OverlayModel, choose_skin, current_skin, toggle_flag, read_reloaded_skins
from overlay_catalog import record_applied, rename_skin, delete_skin, touch, display_skin, ko_name, TRAVELER_NAMES
from overlay_ui import Overlay
from overlay_controls import (select_party, cycle_party, assign_party, party_snapshot, restore_party, party_members,
                              exclude_skin, global_change, party_change, party_pack_change)
from overlay_focus import foreground_game, own_foreground, focus_game, game_window, popup_has_focus, return_focus_from_game
from safe_fs import atomic_json
from party_sync import PartySync, WAIT_SECONDS, CHECK_INTERVAL, RETRY_INTERVAL
from traveler_identity import TRAVELER_LABELS, traveler_key, traveler_member
from tray_icon import TrayIcon
from fast_switch import (LEGACY_PACK_NAME, PACK_NAME, PackBatchControl, PackCompatibilityError, active_packs,
                         build_packages, delete_packages, is_pack_name, known_pack, pack_member_names, pack_names, plan_switch,
                         selected_variant, upgrade_active_pack_keys)
from mods_watch import ModsWatch
from transaction_manager import read_scope, transaction_lock
from field_tracking import (HUD_READ_WINDOW, HUD_REQUEST_WINDOW, FieldInput,
                            calibrate_field, read_field, read_number_switch, window_stamp)


APP_NAME = "GIMI Random Skin Manager"
TIMER_COMPLETED = ('reload_sent','reload_uncertain','selection_saved','fast_switch_sent')
NAVIGATION_REPEAT_DELAY = .32
NAVIGATION_REPEAT_INTERVAL = .11


def reload_snapshot(manager):
    pack_digests={}
    return read_reloaded_skins(manager,pack_digests=pack_digests),pack_digests


def action_status(app,message,*,keep_closed=False):
    if not keep_closed:
        app.status.set(message)
        return
    previous=getattr(app,'status_opens_overlay',True)
    app.status_opens_overlay=False
    try:app.status.set(message)
    finally:app.status_opens_overlay=previous


class App:

    def __init__(self, root):
        self.root = root
        self.root.withdraw()
        self.root.title(APP_NAME)
        self.root.geometry("850x650")
        self.root.minsize(700, 520)

        self.config_file = user_file("config.json")
        self.config = load_config(self.config_file)

        try:
            self.capture_roi = tuple(json.loads((layout_dir()/'layout.json').read_text(encoding='utf8'))['roi'])
        except (OSError, ValueError, KeyError, TypeError):
            self.capture_roi = (0., 0., 1., 1.)

        self.mods_path = tk.StringVar(
            value=self.config.get("mods_path", "")
        )

        self.status = tk.StringVar(
            value="Mods 폴더를 지정해 주세요."
        )

        self.current = tk.StringVar()

        self.database = None
        self.manager = None
        self.characters = []

        self.busy = False
        self.live_pending = threading.Event()
        self.live_request_lock = threading.Lock()
        self.live_worker = ThreadPoolExecutor(max_workers=1)
        self.field_worker=ThreadPoolExecutor(max_workers=1)
        self.interaction_worker=ThreadPoolExecutor(max_workers=1)
        self.field_input=self.field_handled=self.field_work=self.field_session=None
        self.settings_window = None
        self.live_detector = None
        self.live_future = None
        self.mods_watch = None
        self.catalog_future = None
        self.party_sync = None

        self.game = GameDetector(
            self.config["game_executables"]
        )

        self.build_ui()
        self.overlay_model=OverlayModel()
        self.overlay=Overlay(self)
        self.last_game=None
        self.navigation_mode='window'
        self.alt_navigation_repeat=None
        self.backtick_down=False
        self.live_event=None
        self.live_scope=None
        self.live_request=None
        self.overlay_reload_future=None
        self.manual_reload_future=None
        self.manual_reload_wait=None
        self.party_pack_wheel_cid=None
        self.party_pack_wheel_steps=0
        self.overlay_choice_reload=False
        self.package_switching=False
        self.party_skin_steps=None
        self.next_focus_check=0.
        self.status_opens_overlay=True
        self.status.trace_add('write',lambda *_:self.overlay.status(self.status.get(),open_status=self.status_opens_overlay))


        self.hotkey_queue = queue.Queue()

        self.hotkeys = HotkeyManager(
            on_party=lambda: self.enqueue_live("party"),
            on_current=lambda: self.enqueue_live("current"),
            on_manual_reload=lambda hwnd:self.hotkey_queue.put(("manual_reload",hwnd)),
            on_field_input=self.enqueue_field_input,
            on_overlay=lambda action:self.hotkey_queue.put(("overlay",(action,time.monotonic()))),
            on_overlay_wheel=lambda delta,hwnd:self.hotkey_queue.put(("overlay_wheel",(delta,hwnd,time.monotonic()))),
            on_game_wheel=lambda delta,hwnd:self.hotkey_queue.put(("game_wheel",(delta,hwnd,time.monotonic()))),
            on_error=lambda msg: self.hotkey_queue.put(
                ("status", msg)
            )
        )

        self.hotkeys.start()
        self.tray_icon=None
        try:
            self.tray_icon=TrayIcon(self.root,RESOURCE_ROOT/'RSM.ico',self.overlay.focus_for_mouse,self.close)
        except (ImportError,OSError,RuntimeError):
            # The overlay and hotkeys remain usable if the Windows shell is unavailable.
            pass

        # GUI 메인 스레드에서 핫키 이벤트 처리
        self.root.after(16, self.process_hotkey_events)
        self.root.after(8,self.poll_field_input)
        self.global_due=time.monotonic()+self.random_timer_seconds()
        self.root.after(1000,self.global_tick)
        self.root.after(35,self.arrow_tick)

        self.root.protocol("WM_DELETE_WINDOW", self.root.withdraw)

        if self.mods_path.get():
            self.refresh()
        self.root.withdraw()
        if not any(marker in self.status.get() for marker in ("디버그 복구","폴더 작업 복구")):
            self.status.set("실행 중 · F9 / F11" if self.manager else "실행 중 · 설정에서 Mods 폴더 선택")

    def prepare_live_detector(self):
        if self.live_detector is None:
            self.live_detector=make_detector()
        return self.live_detector

    def open_skin_settings(self):
        if self.busy: return
        if not self.database:
            messagebox.showwarning(
                "데이터베이스 없음",
                "먼저 Mods 폴더를 검색해 주세요."
            )
            return

        if self.settings_window is not None and self.settings_window.winfo_exists():
            self.settings_window.lift()
            return
        self.settings_window = SkinSettingsWindow(self.root,self.database).window

    def build_ui(self):
        main = ttk.Frame(self.root, padding=14)
        main.pack(fill="both", expand=True)

        ttk.Label(
            main,
            text=APP_NAME,
            font=("Segoe UI", 19, "bold")
        ).pack(anchor="w")

        path_frame = ttk.LabelFrame(
            main, text="GIMI Mods 폴더", padding=10
        )
        path_frame.pack(fill="x", pady=12)

        ttk.Entry(
            path_frame,
            textvariable=self.mods_path
        ).pack(side="left", fill="x", expand=True)

        ttk.Button(
            main,
            text="캐릭터별 스킨 설정",
            command=self.open_skin_settings
        ).pack(fill="x", pady=(0, 8))

        ttk.Button(
            path_frame,
            text="폴더 선택",
            command=self.choose_folder
        ).pack(side="left", padx=5)

        ttk.Button(
            path_frame,
            text="새로고침",
            command=self.refresh
        ).pack(side="left")

        body = ttk.Frame(main)
        body.pack(fill="both", expand=True)

        left = ttk.LabelFrame(
            body,
            text="수동 파티원",
            padding=10
        )
        left.pack(side="left", fill="both", expand=True)

        self.party_list = tk.Listbox(
            left,
            selectmode="multiple",
            exportselection=False,
            font=("Segoe UI", 11)
        )
        self.party_list.pack(fill="both", expand=True)

        right = ttk.LabelFrame(
            body,
            text="수동 온필드 캐릭터",
            padding=10
        )
        right.pack(
            side="left",
            fill="both",
            expand=True,
            padx=(10, 0)
        )

        self.current_combo = ttk.Combobox(
            right,
            textvariable=self.current,
            state="readonly"
        )
        self.current_combo.pack(fill="x")

        ttk.Label(
            right,
            text=
                "F9: 온필드 캐릭터 랜덤 변경\n"
                "F11: 파티 전체 랜덤 변경\n"
                "F10: 게임 모델 리로드",
            wraplength=300,
            justify="left"
        ).pack(anchor="w", pady=12)

        random_frame = ttk.LabelFrame(
            main, text="랜덤 스킨", padding=10
        )
        random_frame.pack(fill="x", pady=10)

        ttk.Button(
            random_frame,
            text="수동 온필드 랜덤",
            command=self.random_current
        ).pack(side="left", expand=True, fill="x", padx=6)

        ttk.Button(
            random_frame,
            text="수동 파티 랜덤",
            command=self.random_party
        ).pack(side="left", expand=True, fill="x")

        restore = ttk.LabelFrame(
            main, text="기본 스킨 복구", padding=10
        )
        restore.pack(fill="x")

        ttk.Button(
            restore,
            text="전체",
            command=lambda: self.restore("default", "all")
        ).pack(side="left", expand=True, fill="x")

        ttk.Button(
            restore,
            text="파티원",
            command=lambda: self.restore("default", "party")
        ).pack(side="left", expand=True, fill="x", padx=4)

        ttk.Button(
            restore,
            text="온필드",
            command=lambda: self.restore("default", "current")
        ).pack(side="left", expand=True, fill="x")

        preferred = ttk.LabelFrame(
            main, text="선호 스킨 복구", padding=10
        )
        preferred.pack(fill="x", pady=8)

        ttk.Button(
            preferred,
            text="전체",
            command=lambda: self.restore("preferred", "all")
        ).pack(side="left", expand=True, fill="x")

        ttk.Button(
            preferred,
            text="파티원",
            command=lambda: self.restore("preferred", "party")
        ).pack(side="left", expand=True, fill="x", padx=4)

        ttk.Button(
            preferred,
            text="온필드",
            command=lambda: self.restore("preferred", "current")
        ).pack(side="left", expand=True, fill="x")

        ttk.Label(
            main,
            textvariable=self.status,
            foreground="#187a42",
            wraplength=800
        ).pack(anchor="w", pady=8)

    def save_config(self):
        self.config["mods_path"] = str(self.database.mods_path) if self.database else self.config.get("mods_path", "")

        # Keep the previous config intact if disk writing fails.
        self.config_file.parent.mkdir(parents=True,exist_ok=True)
        atomic_json(self.config_file,self.config)

    def choose_folder(self):
        if self.busy: return
        path = filedialog.askdirectory(
            title="GIMI Mods 폴더 선택"
        )

        if path:
            self.mods_path.set(path)
            self.refresh()

    def refresh(self):
        if getattr(self,"overlay_model",None) and self.overlay_model.debug_skins:
            if self.database:self.mods_path.set(str(self.database.mods_path))
            self.status.set("디버그 모드를 먼저 종료하세요.");return
        if self.busy: return
        try:
            old_path=self.database.mods_path.resolve() if self.database else None
            if not self.mods_path.get().strip():raise ValueError("Mods 폴더를 선택하세요")
            db = SkinDatabase(self.mods_path.get(), names_file=names_file(),
                              database_file=user_file("skin_database.json"))
            chars = db.scan()
            manager = SkinManager(db)
            if hasattr(self,'overlay'):
                for cid,info in chars.items():
                    if (LEGACY_PACK_NAME not in pack_names(info) or PACK_NAME in info['known_skins']
                            or info.get('overlay_reloaded_skin')==LEGACY_PACK_NAME
                            or not (manager.mods_path/skin_parent(info,LEGACY_PACK_NAME)/(DISABLED+LEGACY_PACK_NAME)).is_dir()
                            or known_pack(manager,cid,LEGACY_PACK_NAME) is None):
                        continue
                    try:
                        rename_skin(manager,self.overlay_model,self.overlay.store,cid,LEGACY_PACK_NAME,
                                    PACK_NAME,'',package_migration=True)
                    except (OSError,ValueError,RuntimeError):continue
            if self.manager is not None and old_path == db.mods_path.resolve():
                manager.fast_switch_selected.update(self.manager.fast_switch_selected)
            self.database=db;self.characters=chars
            self.manager = manager
            self.watch_mods(db.mods_path)
            recovered_debug=0;recovered_ids=set();scope_changes=set()
            if hasattr(self,'overlay_model'):
                markers={cid:info['overlay_debug_restore'].get('skin') for cid,info in chars.items() if isinstance(info.get('overlay_debug_restore'),dict) and info['overlay_debug_restore'].get('path')==str(db.mods_path.resolve())}
                self.overlay_model.debug_skins=markers
                if markers:
                    try:
                        selected,_=party_change(self.manager,self.overlay_model,list(markers),'debug_off');recovered_debug=len(selected);recovered_ids=set(selected)
                    except Exception as exc:self.status.set(f'이전 디버그 복구 실패 · 디버그 모두 종료 필요: {exc}');return
            if self.manager.scope.restricted:
                plan=self.manager.scope.prepare(refresh=True)
                self.manager.scope.execute(plan)
                scope_changes=plan.changed
            if hasattr(self,"overlay"):
                if old_path!=self.database.mods_path.resolve():
                    self.overlay.alias_view.clear();self.overlay_model.previous.clear();self.overlay_model.pending.clear();self.overlay_model.party=[];self.overlay_model.active=None;self.overlay_model.selected=None;self.overlay_model.complete=False;self.overlay_model.stamp=None;self.overlay_model.party_stamp=None;self.overlay_model.meta=None;self.overlay_model.manual=False;self.overlay_model.party_manual=False
                if old_path!=self.database.mods_path.resolve():
                    saved=self.config.get('overlay_party',{})
                    if isinstance(saved,dict) and saved.get('path')==str(self.database.mods_path.resolve()):restore_party(self.overlay_model,saved,chars.keys() | TRAVELER_NAMES.keys())
                    self.overlay_model.slots=[];self.overlay_model.tracked_active=None;self.overlay_model.last_confirmed_active=None
                    self.field_session=None
                self.overlay_model.pending.update(recovered_ids | scope_changes)
                recognizer=getattr(self.live_detector,'realtime',None)
                if recognizer is not None:recognizer.traveler_db=None
                self.overlay.cache.clear();self.overlay.clear_icon_entry_sources();self.overlay.preview_paths.clear();self.overlay.skin_snapshot.clear();self.overlay.party_pack_previews.clear();self.overlay.portrait_index=None;self.overlay.portraits.clear();self.overlay.render()

            names = sorted(
                self.characters.keys(),
                key=str.casefold
            )

            self.party_list.delete(0, tk.END)

            for name in names:
                folder = self.characters[name]["folder_name"]
                self.party_list.insert(
                    tk.END, f"{name}  [{folder}]"
                )

            self.current_combo["values"] = names

            if names and self.current.get() not in names:
                self.current.set(names[0])

            self.save_config()

            self.status.set(
                f"검색 완료: 캐릭터 {len(names)}명"+(f" · 디버그 복구 {recovered_debug}명 (F10 필요)" if recovered_debug else "")
                +(f" · Traveler 판별 보류 {db.unresolved_traveler_skins}개" if db.unresolved_traveler_skins else "")
                +(" · 중단된 폴더 작업 복구 완료 (F10 필요)" if db.recovered_transaction else "")
                +(" · 스킨 적용 범위 동기화 (F10 필요)" if scope_changes else "")
            )

        except Exception as e:
            self.status.set(f"검색 오류: {e}")

    def get_party_names(self):
        indices = self.party_list.curselection()

        return [
            self.party_list.get(i).split("  [")[0]
            for i in indices
        ]

    def get_targets(self, mode):
        if mode == "all":
            return list(self.characters.keys())

        if mode == "party":
            return self.get_party_names()

        if mode == "current":
            name = self.current.get()

            if not name:
                raise ValueError("온필드 캐릭터를 선택하세요.")

            return [name]

        raise ValueError("잘못된 작업 범위입니다.")

    def run_operation(self, mode, scope):
        if self.busy:
            return

        if not self.manager:
            messagebox.showwarning(
                "경로 필요", "Mods 폴더를 먼저 지정하세요."
            )
            return

        if self.config.get("require_game_foreground", True):
            if not self.game.is_game_foreground():
                self.status.set(
                    "원신이 최상위 창이 아니므로 작업을 취소했습니다."
                )
                return

        if self.config.get('package_only'):
            return self.overlay_party_action(self.get_targets(scope),mode)
        self.busy = True

        try:
            targets = self.get_targets(scope)

            if not targets:
                raise ValueError("작업 대상이 없습니다.")

            if mode == "random":
                result = self.manager.random_many(targets)
                summary = " / ".join(
                    f"{k}: {v}" for k, v in result.items()
                )

            elif mode == "default":
                self.manager.default_many(targets)
                summary = "기본 스킨 복구 완료"

            elif mode == "preferred":
                self.manager.preferred_many(targets)
                summary = "선호 스킨 복구 완료"

            else:
                raise ValueError("알 수 없는 작업입니다.")

            if self.manager.scope.restricted:
                self.overlay.refresh_content()
                if not any(self.manager.scope.applies(cid) for cid in targets):
                    self.status.set(summary+' · 선택 저장')
                    return

            # Do not send reload if game lost foreground.
            if self.config.get("require_game_foreground", True):
                if not self.game.is_game_foreground():
                    raise RuntimeError(
                        "작업 후 원신이 비활성화되어 리로드를 중단했습니다."
                    )

            send_f10()
            self.overlay_model.pending.clear()
            self.save_reload_state(*reload_snapshot(self.manager))

            self.status.set(
                summary + " / F10 입력 전송 완료 (게임 리로드 확인 필요)"
            )

        except Exception as e:
            messagebox.showerror(
                "작업 오류",
                f"{e}\n\n폴더 상태와 로그를 확인하세요."
            )

            self.status.set("작업이 실패했습니다.")

        finally:
            self.busy = False

    def random_party(self):
        self.run_operation("random", "party")

    def mark_live_pending(self):
        with self.live_request_lock:
            if self.live_pending.is_set():
                return False
            self.live_pending.set()
            return True

    def enqueue_live(self, scope, *, timer=False):
        # Hotkey listener only timestamps and queues. Tk owns interaction state.
        if self.mark_live_pending():
            self.hotkey_queue.put(("live",(scope,time.monotonic(),timer)))

    def request_party_sync(self):
        if not self.mark_live_pending():
            return
        now=time.monotonic()
        self.party_sync=PartySync(now,now+WAIT_SECONDS,now)
        self.publish_party_sync(self.party_sync,now)

    def publish_party_sync(self,job,now,*,result=None):
        phase=result or ('갱신 중 · 재시도' if job.retrying else '갱신 중')
        message=f'{phase} · {int(now-job.started)}초'
        detail=job.last_result or '아직 완료된 시도가 없습니다.'
        hint=job.waiting_for
        if job.last_result and (result is not None or (job.future is None and hint=='오른쪽 파티 HUD를 확인합니다.')):
            hint=job.last_result
        presentation=(message,hint,detail,result is None)
        if job.shown!=presentation:
            job.shown=presentation
            self.overlay.party_sync_status(*presentation)

    def release_party_sync(self,job):
        if job.future is not None:
            self.busy=False
        self.party_sync=None
        self.live_pending.clear()

    def finish_party_sync(self,job,now,result):
        job.stopped=True
        job.cancelled.set()
        if job.future is not None:self.overlay.end_status_capture()
        self.publish_party_sync(job,now,result=result)
        if job.future is None or job.future.cancel() or job.future.done():
            self.release_party_sync(job)

    def cancel_party_sync(self):
        job=getattr(self,'party_sync',None)
        if job is not None and not job.stopped:
            self.finish_party_sync(job,time.monotonic(),'갱신 취소')

    def run_party_sync_attempt(self,job,foreground,executables,manager,delay,attempt,deadline):
        if delay:job.cancelled.wait(delay)
        job.check_cancel()
        if not window_matches(foreground):
            return '게임 창 활성화 대기'
        detector=self.prepare_live_detector()
        job.check_cancel()
        remaining=deadline-time.monotonic()
        if remaining<=0:
            return 'OCR 준비 시간 초과'
        evidence=self.field_evidence(attempt) if hasattr(self,'field_worker') else None
        return execute_live(detector,manager,executables,'party',None,
                            observe_only=True,foreground_meta=foreground,event=attempt,
                            budget=min(SYNC_BUDGET,remaining),
                            cancel_check=job.check_cancel,
                            on_hud_ready=lambda:attempt.update(hud_ready=True),
                            hud_evidence=evidence,
                            traveler_identity=self.traveler_setting())

    def tick_party_sync(self):
        job=getattr(self,'party_sync',None)
        if job is None:
            return
        future=job.future
        if job.stopped:
            if future is None or future.done():self.release_party_sync(job)
            return
        now=time.monotonic()
        if future is not None and future.done():
            job.future=None
            self.busy=False
            self.overlay.end_status_capture()
            attempt=job.attempt
            try:
                job.last_result=(attempt.get('reason') or future.result()).removeprefix('취소: ')
                if attempt.get('reason_code')=='hud_layout':
                    job.waiting_for='오른쪽 파티 HUD가 보이면 갱신을 계속합니다.'
                if (now<job.deadline and attempt.get('outcome')=='observed'
                        and attempt.get('verified') and attempt.get('party')):
                    if window_matches(attempt['meta']):
                        changes=self.update_skin_scope_members(attempt['party'],attempt.get('on_field'))
                        self.overlay_model.live_event(attempt)
                        self.remember_field_party(attempt['party'],attempt.get('on_field'))
                        self.save_field_reference(attempt,tuple(attempt['party']))
                        self.save_party()
                        self.overlay.refresh_content()
                        zero=attempt.get('field_calibration')
                        label=''
                        if zero:
                            reference,reason=zero
                            if reason:
                                label=' · '+reason
                                if reference:label+=' · 화살표·숫자 대비 추적 가능'
                            elif reference:
                                mode='정확 흰색' if reference.color_mode=='exact' else '근접 흰색'
                                label=' · 번호판 보정 '+mode
                        self.finish_party_sync(job,now,'파티 갱신 완료'+label+(' · F10 적용 대기' if changes else ''))
                        return
                    job.last_result='저장 전 게임 창 또는 해상도 변경'
            except CancelledError:
                job.last_result='인식 중단'
            except Exception as exc:
                job.last_result=f'파티 갱신 오류 · {exc}'
            if attempt.get('hud_ready') and not job.retrying:
                job.retrying=True
                job.deadline=now+WAIT_SECONDS
            job.next_check=now+RETRY_INTERVAL
        if now>=job.deadline:
            if not job.retrying and job.attempt.get('hud_ready'):
                job.retrying=True
                job.deadline+=WAIT_SECONDS
                job.last_result='첫 파티 인식 시간 초과'
            else:
                if future is not None and not future.done() and not job.last_result:
                    job.last_result='진행 중인 확인의 제한 시간 초과'
                self.finish_party_sync(job,now,'파티 갱신 실패' if job.retrying else '갱신 실패 · 대기 시간 초과')
                return
        if job.future is None and now>=job.next_check:
            job.next_check=now+CHECK_INTERVAL
            executables=tuple(self.config['game_executables'])
            foreground=foreground_game(executables)
            if not self.manager or self.busy:
                job.waiting_for='Mods와 다른 작업 종료 대기'
            elif self.overlay_model.debug_skins:
                job.waiting_for='디버그 모드 종료 대기'
            elif ((self.settings_window is not None and self.settings_window.winfo_exists())
                  or self.overlay.popup or (self.overlay.editor and self.overlay.editor.winfo_exists())):
                job.waiting_for='설정 또는 이미지 편집 창이 닫히기를 기다리는 중'
            elif foreground is None:
                job.waiting_for='게임 창이 활성화되어 있지 않습니다. 게임으로 돌아가면 계속합니다.'
                if not job.focus_requested and own_foreground():
                    job.focus_requested=True
                    try:
                        focus_game(game_window(executables,self.last_game),executables)
                    except Exception as exc:
                        if not job.last_result:job.last_result=str(exc)
            else:
                job.waiting_for='오른쪽 파티 HUD를 확인합니다.'
                job.attempt={}
                self.busy=True
                try:
                    delay=self.overlay.begin_status_capture(foreground,self.capture_roi)
                    job.future=self.live_worker.submit(self.run_party_sync_attempt,job,foreground,
                        executables,self.manager,delay,job.attempt,job.deadline)
                except Exception as exc:
                    self.busy=False
                    self.overlay.end_status_capture()
                    job.last_result=f'화면 확인 실패 · {exc}'
                    job.next_check=now+RETRY_INTERVAL
        self.publish_party_sync(job,now)

    @staticmethod
    def field_evidence(event):
        def receive(image,meta,hud,detector):
            try:event['field_calibration']=calibrate_field(image,meta,hud,detector)
            except (ValueError,RuntimeError):event['field_calibration']=(None,'번호판 좌표 확인 실패')
        return receive

    def save_field_reference(self,event,members):
        result=event.get('field_calibration')
        slot=event.get('active_slot')
        if result is not None and slot and slot<=len(members) and members[slot-1]==event.get('on_field'):
            self.field_session=(result[0],members,slot,result[1])

    def enqueue_field_input(self,slot,hwnd):
        # This runs in the keyboard hook. Never capture or touch Tk here.
        now=time.monotonic()
        previous=self.field_input
        after_other_input=(previous is not None and previous is not self.field_handled
                           and previous.hwnd==hwnd and now-previous.time<HUD_REQUEST_WINDOW
                           and (previous.slot!=slot or previous.after_other_input))
        self.field_input=FieldInput(slot,hwnd,now,after_other_input)

    def poll_field_input(self):
        try:self.track_field_input()
        except (OSError,RuntimeError,ValueError,tk.TclError) as exc:
            self.field_handled=self.field_input
            self.overlay.field_notice(f'온필드 추적 보류 · {exc}')
        finally:self.root.after(8,self.poll_field_input)

    def track_field_input(self):
        request=self.field_input
        now=time.monotonic()
        work=self.field_work
        if work is not None:
            future,started,manager,members,session=work
            if not future.done():
                if request is not None and request is not self.field_handled and now>=request.time+HUD_REQUEST_WINDOW:
                    self.field_handled=request
                    if started is request:self.overlay.field_notice('온필드 유지 · 번호판 확인 시간 초과')
                return
            self.field_work=None
            if started is request and request is not self.field_handled and manager is self.manager:
                self.field_handled=request
                if members!=tuple(self.saved_field_members()) or session is not self.field_session:return
                if now>=request.time+HUD_REQUEST_WINDOW:
                    self.overlay.field_notice('온필드 유지 · 번호판 확인 시간 초과')
                    return
                try:result=future.result()
                except CancelledError:return
                except Exception as exc:
                    self.overlay.field_notice(f'온필드 유지 · HUD 확인 실패 · {exc}')
                    return
                if result is None:
                    self.overlay.field_notice('온필드 유지 · 번호판 미확인')
                    return
                slot,source,meta=result
                if not window_matches(meta) or request is not self.field_input:return
                if time.monotonic()>=request.time+HUD_REQUEST_WINDOW:
                    self.overlay.field_notice('온필드 유지 · 번호판 확인 시간 초과')
                    return
                reference,_,previous,reason=session
                self.field_session=(reference,members,slot,reason)
                if slot!=request.slot and slot==previous and self.overlay_model.tracked_active==members[slot-1]:
                    self.overlay.field_notice(f'온필드 유지 · {request.slot}번 요청 · HUD {slot}번')
                else:
                    self.reflect_field_input(request,members,slot,meta,source)
                return
        if request is None or request is self.field_handled:return
        if not self.manager or now>=request.time+HUD_READ_WINDOW:
            self.field_handled=request
            return
        executables=tuple(self.config['game_executables'])
        meta=foreground_game(executables)
        if not meta or meta['hwnd']!=request.hwnd:
            self.field_handled=request
            return
        members=tuple(self.saved_field_members())
        if not members or request.slot>len(members):
            self.field_handled=request
            if not members:self.overlay.field_notice('온필드 추적 대기 · ↻로 파티를 먼저 확인해 주세요.')
            return
        session=self.field_session
        if not (session and session[0] and session[1]==members and session[0].window==window_stamp(meta)):
            self.field_handled=request
            self.overlay.field_notice('온필드 추적 대기 · ↻로 파티 HUD 위치를 확인해 주세요.')
            return
        def stale():
            return request is not self.field_input or session is not self.field_session
        future=self.field_worker.submit(read_number_switch,session[0],executables,session[2],request,stale,
                                        delay_ms=hud_change_delay_ms(self.config))
        self.field_work=(future,request,self.manager,members,session)

    def reflect_field_input(self,request,members,slot,meta,source):
        model=self.overlay_model
        cid=members[slot-1]
        same=cid==model.tracked_active
        if same and (self.overlay.stage==2 or cid not in model.party or cid==model.active==model.selected):return
        selected=model.selected
        model.track(dict(on_field=cid,party_count=len(members),active_slot=slot,meta=meta,keep_party=True))
        if self.overlay.stage==2:model.selected=selected
        self.overlay.refresh_field_selection()
        def notice():
            if request is self.field_input and cid==model.tracked_active:
                elapsed=round((time.monotonic()-request.time)*1000)
                observed=f' · {request.slot}번 요청, HUD {slot}번' if slot!=request.slot else ''
                self.overlay.field_notice(f'온필드 · {ko_name(self.database,cid)} · {source}{observed} · {elapsed} ms')
        self.root.after_idle(notice)

    def start_live(self,scope,timestamp,timer=False):
        quiet=timer and self.config.get('global_random_quiet',False)
        keep_closed=not timer and self.config.get('overlay_hide_status_hotkeys',False)

        def skip(message):
            self.live_pending.clear()
            if timer:
                self.finish_timer('stopped')
                if message:message='타이머 재시도 대기 · '+message
            if message and not quiet:action_status(self,message,keep_closed=keep_closed)

        if timer and not self.config.get('global_random_enabled'):
            skip(None);return
        if self.overlay_model.debug_skins:
            skip("디버그 모드를 종료한 뒤 F9/F11을 사용하세요.");return
        if (self.settings_window is not None and self.settings_window.winfo_exists()) or self.overlay.popup:
            skip("스킨 설정 창을 닫은 뒤 F9/F11을 사용하세요.")
            return
        if self.busy or not self.manager or time.monotonic()-timestamp>5.0:
            reason='busy' if self.busy else 'manager_not_ready' if not self.manager else 'stale_event'
            skip({'busy':'다른 작업 진행 중','manager_not_ready':'Mods 초기화되지 않음','stale_event':'단축키 대기 시간 초과'}[reason])
            return
        executables=tuple(self.config["game_executables"])
        foreground=foreground_game(executables)
        if not foreground:
            skip("원신이 활성 창이 아닙니다.")
            return
        if self.overlay.editor and self.overlay.editor.winfo_exists():
            skip('대표 이미지 편집을 닫아 주세요.');return
        manual_f9=scope=='current' and not timer
        field_input=getattr(self,'field_input',None)
        if (manual_f9 and field_input and field_input.hwnd==foreground['hwnd']
                and field_input is not self.field_handled and time.monotonic()<field_input.time+HUD_REQUEST_WINDOW):
            self.root.after(8,lambda:self.start_live(scope,timestamp,timer))
            return
        skin_scope=getattr(self.manager,'scope',None)
        ranged=skin_scope is not None and skin_scope.restricted
        saved_active=None
        if timer and scope=='current':saved_active=self.last_field_character()
        if not timer and scope=='party' and ranged and skin_scope.mode=='current':
            saved_active=next(iter(skin_scope.members),None)
            scope='current'
        saved_party=None
        if scope!='all' and saved_active is None:
            if not timer and ranged and skin_scope.mode=='party':
                saved_party=skin_scope.members
            else:
                saved_party=self.saved_field_members()
        stored_party=scope=='party' and bool(saved_party)
        stored_apply=scope=='all' or stored_party or saved_active is not None
        if timer:self.timer_started=time.monotonic()
        self.busy=True
        self.live_scope=scope;self.live_request=timer
        self.live_event={'used_saved_party':stored_party,'used_saved_active':saved_active is not None,
                         'capture_hidden':not stored_apply,'target':foreground,'quiet':quiet,'keep_status_closed':keep_closed}
        capture_quiet=quiet or keep_closed
        overlay_delay=0. if stored_apply else self.overlay.begin_status_capture(foreground,self.capture_roi,quiet=capture_quiet)
        manager=self.manager
        event=self.live_event
        self.live_progress_due=time.monotonic()+.18
        field_session=getattr(self,'field_session',None) if manual_f9 else None
        unresolved=(field_input and field_input.hwnd==foreground['hwnd'] and field_session
                    and field_session[2]!=field_input.slot and time.monotonic()-field_input.time<.55)
        current_calibration=(not unresolved and field_session and field_session[0]
                             and field_session[1]==tuple(self.saved_field_members())
                             and field_session[0].window==window_stamp(foreground))
        evidence=self.field_evidence(event) if not stored_apply and hasattr(self,'field_worker') else None
        def stale_field():
            latest=getattr(self,'field_input',None)
            return latest is not field_input and latest is not None and latest.hwnd==foreground['hwnd']
        def check_target(meta):
            return not (manual_f9 and stale_field()) and window_matches(meta)
        field_options={'hud_evidence':evidence} if evidence is not None else {}
        if manual_f9 and evidence is not None:field_options['check_window']=check_target
        def work():
            if overlay_delay:time.sleep(overlay_delay)
            effective_active=saved_active
            if current_calibration:
                reference,members,slot,_=field_session
                if found:=read_field(reference,executables,slot,time.monotonic()+.027,stale_field):
                    effective_active=members[slot-1]
                    event['field_source']=found[1]+' 추적'
            detector=None if stored_apply or effective_active is not None else self.prepare_live_detector()
            keyboard=WindowsKeyboard()
            event['initial_keys']=keyboard.blocked_keys()
            gate=ModifierGate(keyboard)
            if scope=='all':hard=float('inf')
            elif timer:hard=TIMER_ATTEMPT_BUDGET
            else:hard=SYNC_BUDGET if saved_party is not None and not stored_apply else LIVE_BUDGETS[scope]
            def wait_for_release(meta):
                return gate.wait(lambda:window_matches(meta),lambda keys:event.update(waiting_keys=keys))
            message=execute_live(detector,manager,executables,scope,
                                lambda:send_f10(keyboard=keyboard),
                                event=event,budget=hard-RELOAD_SETTLE_SECONDS-RELOAD_HOLD_SECONDS,
                                reload_wait=wait_for_release,key_snapshot=keyboard.blocked_keys,
                                saved_party=saved_party,foreground_meta=foreground,timer=timer,
                                traveler_identity=self.traveler_setting(),saved_active=effective_active,
                                send_switch=send_switch_key,package_only=self.config.get('package_only',False),**field_options)
            if event.get('reload_sent'):
                manager.fast_switch_selected.clear()
                event['reloaded_skins'],event['pack_digests']=reload_snapshot(manager)
            return message
        self.live_future=self.live_worker.submit(work)

    def process_hotkey_events(self):
        try:self._process_hotkey_events()
        except Exception as exc:
            self.status.set(f'입력 처리 오류 · {exc}')
        finally:
            try:self.root.after(16,self.process_hotkey_events)
            except tk.TclError:pass

    def _process_hotkey_events(self):
        if getattr(self,'mods_watch',None) is not None:self.tick_mods_watch()
        if self.live_future is not None and self.live_future.done():
            event=self.live_event or {}
            timer=self.live_request
            quiet=event.get('quiet',False)
            keep_closed=event.get('keep_status_closed',False)
            try:
                message=self.live_future.result()
                self.overlay_model.live_event(event)
                outcome=event.get('outcome')
                kind=TIMER_SCOPES[self.live_scope]
                if outcome=='reload_sent':
                    selected=event['selected']
                    if len(selected)==1:
                        cid,skin=next(iter(selected.items()))
                        detail=f'{cid} · {display_skin(self.database,cid,skin)}'
                    else:
                        detail=f'{kind} {len(selected)}명 변경' if selected else '스킨 적용 범위 갱신'
                    if event.get('skipped'):detail+=f" · 유지 {len(event['skipped'])}명"
                    if event.get('used_saved_party'):detail='저장 파티 · '+detail
                    if event.get('used_saved_active'):detail='저장 온필드 · '+detail
                    if event.get('party_auto_refreshed'):detail+=' · 파티 갱신'
                    if event.get('migoto_assisted'):detail+=' · 3DMigoto 보조'
                    if event.get('fast_switches'):detail+=f" · 패키지 {len(event['fast_switches'])}명 전환"
                    short=f'{detail} · F10 전송'
                elif outcome=='reload_uncertain':
                    short='폴더 변경 완료 · 게임에서 F10 확인'
                else:
                    short=event.get('reason') or message
                    if event.get('party_auto_refreshed') and event.get('verified'):
                        short='파티 갱신 · '+short
                if timer:
                    prefix='타이머' if outcome in TIMER_COMPLETED else '타이머 재시도 대기'
                    short=prefix+' · '+short
                elif self.live_scope=='current' and (source:=event.get('field_source')):
                    label={'ocr':'OCR 확인','cache':'기존 HUD 캐시','portrait':'초상화 확인','migoto':'OCR 확인'}.get(source,source)
                    short=label+' · '+short
                if not quiet:action_status(self,short,keep_closed=keep_closed)
                if event.get('verified'):
                    try:
                        if event.get('party'):
                            self.remember_field_party(event['party'],event.get('on_field'))
                            self.save_party()
                        elif event.get('on_field'):
                            self.remember_field_active(event['on_field'])
                        self.save_field_reference(event,tuple(self.saved_field_members()))
                    except OSError:
                        if not quiet:action_status(self,short+' · 파티 저장 실패',keep_closed=keep_closed)
                if event.get('committed') or event.get('fast_switches'):
                    try:record_applied(self.database,event['selected'] if event.get('committed') else {},
                                       reloaded=event.get('reloaded_skins'),pack_variants=event.get('fast_switches'),
                                       pack_digests=event.get('pack_digests'))
                    except Exception:
                        if not quiet:action_status(self,short+' · 적용 기록 저장 실패',keep_closed=keep_closed)
            except Exception as exc:
                if not quiet:action_status(self,f'실시간 작업 오류: {exc}',keep_closed=keep_closed)
            finally:
                self.live_future=None
                self.busy=False
                self.live_pending.clear()
                if timer:self.finish_timer(event.get('outcome'))
                if event.get('modifier_notice'):self.overlay.dismiss_party_sync()
                try:
                    if not (timer and quiet) or event.get('verified') or event.get('committed') or event.get('fast_switches'):
                        self.overlay.refresh_content()
                finally:
                    if event.get('capture_hidden'):
                        if quiet or keep_closed:self.overlay.end_status_capture(quiet=True)
                        else:self.overlay.end_status_capture()
        if (self.live_future is not None and time.monotonic()>=self.live_progress_due
                and not (self.live_event or {}).get('quiet')):
            event=self.live_event or {}
            phase=event.get('phase')
            preparing=phase in ('initial_hud_ocr','party_refresh','skin_plan')
            held=event.get('waiting_keys',[]) if phase in ('modifier_wait','modifier_wait_hud') else (
                event.get('initial_keys',[]) if preparing else [])
            if preparing and held and not set(held)-PACKAGE_MODIFIERS:
                # Preparation has not determined whether this will need F10.
                held=[]
            message={
                'modifier_wait':(' + '.join(held)+' 키를 떼면 적용합니다.' if held else '입력 상태 확인 중…'),
                'live_verification':'최신 게임 화면 확인 중…',
                'party_refresh':'새 파티 편성 확인 중…',
                'skin_plan':'스킨 변경 준비 중…',
                'folder_transaction':'스킨 폴더 변경 중…',
                'reload':'게임에 F10 전송 중…',
                'fast_switch':'빠른 전환 키 전송 중…',
            }.get(phase,'현재 파티 확인 중…' if self.live_scope=='party' else '온필드 확인 중…')
            if held:
                notice=(' + '.join(held)+' 키를 떼면 적용합니다.',
                        '키가 풀리면 오른쪽 파티 HUD를 다시 확인합니다.' if phase=='modifier_wait_hud'
                        else '스킨 후보와 현재 게임 화면을 확인 중입니다.' if preparing
                        else '준비 완료 · 키 해제 대기 중')
                if event.get('modifier_notice')!=notice:
                    event['modifier_notice']=notice
                    self.overlay.skin_modifier_status(*notice)
            else:
                if event.pop('modifier_notice',None):self.overlay.dismiss_party_sync()
                if self.status.get()!=message:action_status(self,message,keep_closed=event.get('keep_status_closed',False))
        if self.overlay_reload_future is not None and self.overlay_reload_future.done():
            self._finish_overlay_reload()
        if getattr(self,'manual_reload_future',None) is not None and self.manual_reload_future.done():
            self.finish_manual_reload()
        self.tick_party_sync()
        if not self.busy and time.monotonic()>=self.next_focus_check:
            self.next_focus_check=time.monotonic()+.25
            meta=foreground_game(self.config["game_executables"])
            if meta:self.last_game=meta
        try:
            while True:
                kind,value=self.hotkey_queue.get_nowait()
                try:
                    if kind=="status":
                        self.status.set(value)
                    elif kind=="live": self.start_live(*value)
                    elif kind=="overlay": self.overlay_hotkey(*value)
                    elif kind=="manual_reload": self.observe_manual_reload(value)
                    elif kind in ('overlay_wheel','game_wheel') and time.monotonic()-value[2]<=.5:
                        self.handle_package_wheel(*value,allow_overlay=kind=='overlay_wheel')
                except Exception as exc:
                    quiet=kind=='live' and value[2] and self.config.get('global_random_quiet',False)
                    keep_closed=(kind in ('game_wheel','overlay_wheel') or (kind=='overlay' and value[0] in ('back','next'))
                                 or (self.config.get('overlay_hide_status_hotkeys',False)
                                     and ((kind=='live' and not value[2]) or (kind=='overlay' and value[0]=='reload'))))
                    if kind=='live' and self.live_future is None:
                        self.busy=False;self.live_pending.clear()
                        if quiet or keep_closed:self.overlay.end_status_capture(quiet=True)
                        else:self.overlay.end_status_capture()
                        if value[2]:self.finish_timer('stopped')
                    if not quiet:action_status(self,f'입력 처리 오류: {exc}',keep_closed=keep_closed)
        except queue.Empty:
            pass

    def watch_mods(self,path):
        if self.mods_watch is not None:
            if self.mods_watch.root == path:return
            self.mods_watch.close()
            self.mods_watch=None
        try:self.mods_watch=ModsWatch(path)
        except (ImportError,OSError,RuntimeError):pass

    def tick_mods_watch(self):
        if self.catalog_future is not None:
            if not self.catalog_future.done():return
            future,self.catalog_future=self.catalog_future,None
            try:
                database,characters,scope_state,changed=future.result()
                self.database=self.manager.db=database
                self.characters=characters
                self.manager.scope.state=scope_state
                self.manager.fast_switch_packs.clear()
                self.overlay_model.pending.update(changed)
                self.busy=False
                self.overlay.refresh_catalog()
                names=sorted(characters,key=str.casefold)
                self.party_list.delete(0,tk.END)
                for name in names:self.party_list.insert(tk.END,f'{name}  [{characters[name]["folder_name"]}]')
                self.current_combo['values']=names
                if self.current.get() not in names:self.current.set(names[0] if names else '')
            except Exception as exc:
                self.status.set(f'Mods 자동 갱신 보류 · {exc}')
            finally:self.busy=False
            return
        if (self.busy or self.live_pending.is_set() or not self.manager or self.overlay_model.debug_skins
                or (self.settings_window is not None and self.settings_window.winfo_exists())
                or (self.overlay.editor is not None and self.overlay.editor.winfo_exists())):
            return
        if not self.mods_watch.ready():return
        database=copy(self.database)
        scope=copy(self.manager.scope)
        probe=copy(self.manager)
        probe.db=database
        scope.manager=probe

        def update():
            database.data=deepcopy(database.data)
            characters=database.scan()
            plan=scope.prepare(refresh=True) if scope.restricted else None
            if plan is not None:scope.execute(plan)
            return database,characters,scope.state,plan.changed if plan is not None else ()

        self.catalog_future=self.interaction_worker.submit(update)
        self.busy=True

    def overlay_allowed(self):
        if self.busy or not self.manager or self.live_pending.is_set():return False
        if self.overlay.popup or (self.settings_window is not None and self.settings_window.winfo_exists()):return False
        if self.overlay.editor and self.overlay.editor.winfo_exists():return False
        return True

    def create_fast_switch_pack(self,cid):
        if not self.overlay_allowed():return
        if self.overlay_model.debug_skins:
            self.status.set('디버그 모드를 먼저 종료하세요.')
            return
        names=pack_names(self.manager.db.data['characters'][cid])
        self.overlay.create_package_dialog(cid,names)

    def set_package_only(self,value,done=None):
        before=self.config.get('package_only',False)
        value=bool(value)
        if value==before:
            if done:done('설정을 저장했습니다.')
            return
        if self.busy or self.live_pending.is_set():raise ValueError('다른 작업이 진행 중입니다.')
        if value and self.overlay_model.debug_skins:raise ValueError('디버그 모드를 먼저 종료하세요.')
        old_seconds=self.random_timer_seconds()
        old_due=getattr(self,'global_due',None)
        self.config['package_only']=value
        self.config['global_random_seconds']=self.random_timer_seconds()
        def restore():
            self.config.update(package_only=before,global_random_seconds=old_seconds)
            if old_due is not None:self.global_due=old_due
        try:self.save_config()
        except (OSError,ValueError):
            restore()
            raise
        if self.config.get('global_random_enabled'):
            self.global_due=time.monotonic()+self.random_timer_seconds()
        if not value or self.manager is None:
            if done:done('설정을 저장했습니다.')
            return
        manager=self.manager
        changes=OverlayModel()
        self.busy=True
        ids=tuple(manager.db.data['characters'])
        try:future=self.interaction_worker.submit(lambda:party_pack_change(manager,changes,ids,enable_only=True))
        except RuntimeError:
            self.busy=False
            restore()
            self.save_config()
            raise

        def finish():
            if not future.done():
                self.root.after(16,finish)
                return
            try:selected,_,issues=future.result()
            except Exception as exc:
                self.busy=False
                restore()
                try:self.save_config()
                except (OSError,ValueError):pass
                message=f'전체 패키지 선택 실패 · {exc}'
                self.status.set(message)
                if done:done(message)
                return
            self.overlay_model.previous.update(changes.previous)
            self.overlay_model.pending.update(changes.pending)
            summary=f'패키지 한정 변경 · {len(selected)}명 패키지 선택'
            if issues:summary+=f' · 확인 필요 {len(issues)}명'
            self.status.set(summary)
            self.overlay.refresh_content()
            if done:done(summary)
            if changes.pending:self._begin_overlay_reload(explicit=True)
            else:self.busy=False
        self.root.after(16,finish)

    def start_pack_job(self,action,*,cid=None,overwrite=None,progress,done):
        if self.busy or self.live_pending.is_set() or self.manager is None:
            raise ValueError('Mods 경로와 진행 중인 작업을 확인해 주세요.')
        if self.overlay_model.debug_skins:raise ValueError('디버그 모드를 먼저 종료하세요.')
        manager=self.manager
        control=PackBatchControl()
        ids=tuple(manager.db.data['characters']) if cid is None else (cid,)
        latest=[None]
        last=None

        def report(count,total,phase):latest[0]=(count,total,phase)

        def work():
            if action=='delete':
                count,pending,recovery=delete_packages(manager,control=control,progress=report)
                return f'스킨 패키지 {count}개 삭제',bool(count),pending,recovery
            built,skipped,pending,recovery=build_packages(manager,ids,bulk=cid is None,
                    overwrite={cid:overwrite} if overwrite else None,control=control,progress=report)
            if cid is not None:
                count,excluded=built[cid]
                label=f'스킨 {count}개 패키지 {"덮어쓰기" if overwrite else "제작"} 완료'
                if excluded:label+=f' · 호환 제외 {excluded}개'
            else:
                label=f'스킨 패키지 {len(built)}개 제작 · 건너뜀 {len(skipped)}명'
            return label,bool(built),pending,recovery

        self.busy=True
        try:future=self.interaction_worker.submit(work)
        except Exception:
            self.busy=False
            raise

        def finish():
            nonlocal last
            if latest[0] is not None and last!=latest[0]:
                last=latest[0]
                progress(*last)
            if not future.done():
                self.root.after(50,finish)
                return
            self.busy=False
            detail=''
            try:
                label,changed,pending,recovery=future.result()
                if changed:
                    self.overlay_model.pending.update(pending)
                    self.refresh()
                if pending:label+=' · 적용은 F10'
                if recovery:label+=f' · 보관 폴더 {len(recovery)}개'
            except CancelledError:
                label='취소됨 · 이전 상태로 복구했습니다.'
            except PackCompatibilityError as exc:
                label=str(exc)
                detail=exc.details
            except Exception as exc:
                label=f'스킨 패키지 작업 중단 · {exc}'
            self.status.set(label)
            done(label,detail)

        self.root.after(50,finish)
        return control.cancel

    def overlay_hotkey(self,action,timestamp):
        if time.monotonic()-timestamp>.75:return
        in_game=self.game.is_game_foreground()
        if not (in_game or own_foreground()):return
        if action=='focus' and self.overlay.stage>=0 and not self.overlay.body_hidden:
            if getattr(self.overlay,'modal',False) or getattr(self.overlay,'capture_hidden',False):return
            self.alt_navigation_repeat=None
            if not in_game:
                executables=tuple(self.config['game_executables'])
                meta=game_window(executables,self.overlay.game_meta or self.last_game)
                if meta:
                    try:focus_game(meta,executables)
                    except RuntimeError:pass
            self.overlay.close_from_hotkey()
            return
        if action=='reload' and self.busy and (getattr(self,'package_switching',False)
                or getattr(self.overlay,'pending_icon_skin',None) is not None):
            if getattr(self,'config',{}).get('overlay_hide_status_hotkeys',False):
                self.overlay_reload(explicit=True,keep_closed=True)
            else:self.overlay_reload(explicit=True)
            return
        if action in ('back','next') and (self.overlay.stage<0 or self.overlay.body_hidden):
            self.alt_navigation_repeat=None
            if in_game:self.hidden_package_step(-1 if action=='back' else 1)
            return
        if self.busy:return
        if self.overlay.popup or (self.overlay.editor and self.overlay.editor.winfo_exists()):return
        if self.settings_window is not None and self.settings_window.winfo_exists():return
        self.alt_navigation_repeat=None
        if action=='focus':
            self.navigation_mode='character'
            self.overlay.focus_for_mouse()
            self.status.set('캐릭터 전환 상태')
        elif action=='reload':
            if getattr(self,'config',{}).get('overlay_hide_status_hotkeys',False):
                self.overlay_reload(explicit=True,keep_closed=True)
            else:self.overlay_reload(explicit=True)
        elif action=='toggle_mode':
            if self.overlay.stage<0 or self.overlay.body_hidden:
                self.overlay.reopen()
            else:
                self.navigation_mode='character' if self.navigation_mode=='window' else 'window'
            self.status.set('창 전환 상태' if self.navigation_mode=='window' else '캐릭터 전환 상태')
        elif action in ('back','next'):
            if self.overlay.stage==0 or self.navigation_mode=='window':
                self.overlay.step(-1 if action=='back' else 1)
            elif self.overlay.stage>0 and not self.overlay.body_hidden and self.overlay_model.selected:
                self.overlay.activity()
                self.overlay.navigate(action,alt=True)
                self.alt_navigation_repeat=(action,self.overlay.stage,time.monotonic()+NAVIGATION_REPEAT_DELAY)

    def overlay_preview_select(self,cid,reload):
        if not self.overlay_allowed():return
        self.manual_select(cid)
        if reload:self.overlay_reload()
        return True

    def overlay_action(self,cid,action,skin=None,reload=False):
        if not self.overlay_allowed():return
        if self.overlay.stage==2:self.overlay_model.selected=cid
        if cid in self.overlay_model.debug_skins:return self.overlay_party_action([cid],action,skin,reload)
        if (self.overlay.stage==2 and getattr(self.overlay,'party_view_return',None) is not None
                and action=='select' and self.overlay.loaded_party_pack(cid) is not None):
            return self.apply_loaded_packages((cid,),action,skin)
        if self.config.get('package_only') and self.can_quick_select(cid,action,skin):
            return self.apply_loaded_packages((cid,),action,skin)
        if self.overlay.stage==1 and action in ('next','back') and not reload:
            return self.step_party_skin(cid,1 if action=='next' else -1)
        if action=='select' and (self.overlay.stage==1 or (self.overlay.stage==2 and self.overlay.icon_mode)):
            return self.start_collection_icon_choice(cid,skin,reload)
        self.busy=True
        try:
            value=choose_skin(self.manager,self.overlay_model,cid,action,skin)
            applies=self.manager.scope.applies(cid)
            self.status.set(f'{cid}: {display_skin(self.database,cid,value)} · '+('적용 대기' if applies else '선택 저장 · 게임은 기본 스킨'))
            try:record_applied(self.database,{cid:value})
            except Exception as exc:self.status.set(f"폴더 변경 완료 · 기록 저장 실패: {exc}")
        except Exception as exc:
            self.status.set(f'변경 중단: {exc}');self.busy=False;self.overlay.refresh_content();return
        if reload and applies:self._begin_overlay_reload()
        else:self.busy=False;self.overlay.refresh_content(cid)
        return True

    def toggle_party_pack(self,cid):
        if not self.overlay_allowed():return
        info=self.manager.db.data['characters'].get(cid)
        packages=pack_names(info or {})
        names=[name for name in packages if name not in info['excluded_skins']]
        if not names:
            if packages:self.status.set('Collection에서 스킨 패키지의 제외를 해제해 주세요.')
            return
        target=PACK_NAME if PACK_NAME in names else names[0]
        if self.overlay.party_pack_selected(cid,self.overlay.skin(cid)):
            previous=info.get('overlay_pack_previous')
            target=previous if previous in info['known_skins'] and previous not in info['excluded_skins'] else None
        return self.start_collection_icon_choice(cid,target,True)

    def toggle_party_packs(self,ids):
        if not self.overlay_allowed():return False
        manager=self.manager
        changes=OverlayModel()
        changes.debug_skins=self.overlay_model.debug_skins.copy()
        self.busy=True
        future=self.interaction_worker.submit(party_pack_change,manager,changes,tuple(ids))

        def finish():
            if not future.done():
                self.root.after(16,finish)
                return
            try:selected,enable,issues=future.result()
            except Exception as exc:
                self.busy=False
                self.status.set(f'파티 패키지 변경 중단 · {exc}')
                return
            if not selected:
                self.busy=False
                self.status.set(issues[0] if issues else '파티에 적용할 스킨 패키지가 없습니다.')
                return
            self.overlay_model.previous.update(changes.previous)
            self.overlay_model.pending.update(changes.pending)
            needs_reload=any(manager.scope.applies(cid) for cid in changes.pending)
            self.overlay.refresh_content()
            status=f'파티 패키지 {"켜기" if enable else "끄기"} · {len(selected)}명'
            if issues:status+=f' · {issues[0]}'
            self.status.set(status+(' · 적용 대기' if needs_reload else ' · 선택 저장'))
            if needs_reload:self._begin_overlay_reload()
            else:self.busy=False

        self.root.after(16,finish)
        return True

    def change_skin_file(self,cid,skin,operation,*,name=None,alias=None,done=None):
        if self.busy or self.live_pending.is_set() or self.manager is None:return False
        manager,store=self.manager,self.overlay.store
        info=manager.db.data['characters'].get(cid)
        if info is None or skin not in info['known_skins']:return False
        old_path=str(manager.mods_path/skin_parent(info,skin)/skin)

        def work():
            if operation=='delete':
                return None,delete_skin(manager,self.overlay_model,store,cid,skin)
            if operation=='alias':
                if manager.preview_folder(cid,skin) is None:raise ValueError('스킨 폴더를 찾을 수 없습니다.')
                touch(manager.db,cid,skin,alias=alias.strip(),edited=time.time_ns())
                return skin,[]
            return rename_skin(manager,self.overlay_model,store,cid,skin,name,alias),[]

        self.busy=True
        future=self.interaction_worker.submit(work)
        def finish():
            if not future.done():
                self.root.after(16,finish)
                return
            self.busy=False
            try:target,issues=future.result()
            except Exception as exc:
                if done is not None:done(str(exc))
                else:self.status.set(f'스킨 작업 실패 · {exc}')
                return
            if done is not None:done(None)
            self.overlay.skin_file_changed(cid,skin,target,old_path)
            message=f'스킨 삭제 · {skin}' if target is None else f'스킨 이름 저장 · {display_skin(self.database,cid,target)}'
            self.status.set(message+(f' · 기록 저장 보류 · {issues[0]}' if issues else ''))
        self.root.after(16,finish)
        return True

    def step_party_skin(self,cid,steps):
        if self.overlay.pending_icon_skin is not None and self.overlay.pending_icon_skin[0]==cid:
            queued=self.party_skin_steps
            self.party_skin_steps=(cid,steps+(queued[1] if queued and queued[0]==cid else 0))
            return True
        if not steps or not self.overlay_allowed():return False
        info=self.manager.db.data['characters'].get(cid)
        if info is None:return False
        skins=[name for name in info['known_skins'] if name not in info['excluded_skins'] and not is_pack_name(name)]
        if not skins:return False
        before=self.overlay.skin(cid)
        index=skins.index(before) if before in skins else (-1 if steps>0 else 0)
        target=skins[(index+steps)%len(skins)]
        if target==before:return False
        self.overlay.applied_preview=None
        self.overlay.motion=(cid,before,'back' if steps<0 else 'next',target)
        return self.start_collection_icon_choice(cid,target,False)

    def can_quick_select(self,cid,action,skin=None):
        if cid in self.overlay_model.pending or cid in self.overlay_model.debug_skins:return False
        if action not in ('random','preferred','select','previous','next','back'):return False
        loaded=self.overlay.loaded_party_pack(cid)
        if loaded is None:return False
        if action in ('random','next','back'):return True
        if action=='preferred':skin=self.manager.db.data['characters'][cid].get('preferred_skin')
        elif action=='previous':skin=self.overlay_model.previous.get(cid)
        return skin is not None and skin in pack_member_names(self.manager,cid,loaded[1])

    def apply_loaded_packages(self,ids,action,skin=None,*,from_settings=False):
        if self.busy or not self.manager or self.live_pending.is_set():return False
        if action not in ('random','preferred','select','previous','next','back') or (action=='select' and skin is None):
            self.status.set('스킨 패키지 한정 · 이 작업은 적용할 수 없습니다.')
            return False
        manager,overlay=self.manager,self.overlay
        entries=manager.db.data['characters']
        ids=tuple(cid for cid in dict.fromkeys(ids)
                  if cid not in self.overlay_model.debug_skins
                  and cid not in self.overlay_model.pending
                  and is_pack_name(entries.get(cid,{}).get('overlay_reloaded_skin')))
        if not ids:
            self.status.set('전환 가능한 패키지 없음 · 적용 대기 상태라면 F10을 눌러 주세요.')
            return False
        executables=tuple(self.config['game_executables'])
        meta=foreground_game(executables)
        owner=overlay.popup if from_settings else overlay.win
        restore=meta is None and (own_foreground() if from_settings else popup_has_focus(owner))
        if restore:meta=game_window(executables,overlay.game_meta or self.last_game)
        if meta is None:
            self.status.set('패키지를 전환하려면 게임 창을 활성화해 주세요.')
            return False

        def work():
            sent={};previous={};error=None
            with transaction_lock(manager.mods_path):
                if read_scope(manager.mods_path)!=manager.scope.state:
                    raise RuntimeError('스킨 적용 범위가 바뀌었습니다.')
                packs=active_packs(manager)
                for cid in ids:
                    pack=packs.get(cid)
                    if pack is None or (len(ids)>1 and pack.address is None):continue
                    wanted=entries[cid].get('preferred_skin') if action=='preferred' else (
                        self.overlay_model.previous.get(cid) if action=='previous' else skin)
                    if action in ('preferred','previous') and wanted is None:continue
                    steps={'next':1,'back':-1}.get(action)
                    request=plan_switch(manager,cid,pack,steps=steps,skin=wanted)
                    if request is None:continue
                    try:
                        if not window_matches(meta):raise RuntimeError('게임 창이 바뀌었습니다.')
                        before=selected_variant(manager,cid,pack)
                        send_switch_key(request.key,allow_modifiers=request.modifiers)
                    except RuntimeError as exc:
                        error=str(exc)
                        break
                    previous[cid]=before
                    manager.fast_switch_selected[(cid,request.digest)]=request.skin
                    sent[cid]={'digest':request.digest,'skin':request.skin}
            try:record_applied(manager.db,{},pack_variants=sent)
            except (OSError,ValueError) as exc:error=str(exc)
            return sent,previous,error

        was_modal=overlay.modal
        try:
            if restore:
                if from_settings:overlay.modal=True
                focus_game(meta,executables)
            future=self.interaction_worker.submit(work)
        except (OSError,RuntimeError) as exc:
            overlay.modal=was_modal
            self.status.set(f'패키지 전환 보류 · {exc}')
            return False
        self.busy=True
        self.package_switching=True
        self.overlay_choice_reload=False
        def finish():
            if not future.done():
                self.root.after(16,finish)
                return
            self.busy=False
            self.package_switching=False
            reload_after=self.overlay_choice_reload
            self.overlay_choice_reload=False
            try:
                sent,previous,error=future.result()
                self.overlay_model.previous.update(previous)
                label=f'스킨 패키지 {len(sent)}명 전환' if sent else '패키지 안에 변경할 스킨이 없습니다.'
                self.status.set(label+(f' · {error}' if error else ''))
                if sent:overlay.refresh_content()
            except Exception as exc:self.status.set(f'패키지 전환 보류 · {exc}')
            finally:
                if restore and owner is not None and owner.winfo_exists() and not overlay.hotkey_hidden:
                    return_focus_from_game(owner,meta['hwnd'])
                overlay.modal=was_modal
            if reload_after=='closed':self.overlay_reload(keep_closed=True)
            elif reload_after:self.overlay_reload()
        self.root.after(16,finish)
        return True

    def last_field_character(self):
        record=self.configured_field_party()
        active=getattr(self.overlay_model,'tracked_active',None) or record.get('active')
        if active and active in self.manager.db.data['characters'] and (not record.get('party') or active in record['party']):
            return active
        return None

    def hidden_package_step(self,steps,source=None):
        overlay=self.overlay
        if overlay.stage>=0 and not overlay.body_hidden:return False
        return bool(self.field_package_step(steps,source))

    def handle_package_wheel(self,delta,hwnd,received_at,*,allow_overlay):
        if not delta:return
        overlay=self.overlay
        party_collection=overlay.stage==2 and not overlay.body_hidden and overlay.party_view_return is not None
        if not party_collection:
            steps=(-1 if delta>0 else 1)*max(1,abs(delta)//120)
            if self.field_package_step(steps,hwnd) is not None:return
        if allow_overlay:self.overlay.handle_routed_wheel(delta,hwnd,received_at)

    def field_package_step(self,steps,source=None):
        overlay=self.overlay
        if not self.manager or overlay.capture_hidden:return None
        meta=foreground_game(self.config['game_executables'])
        if not meta or (source is not None and source!=meta['hwnd']):return None
        cid=self.last_field_character()
        if cid is None or overlay.loaded_party_pack(cid) is None:return None
        field=getattr(self,'field_input',None)
        if (field is not None and field.hwnd==meta['hwnd'] and field is not self.field_handled
                and time.monotonic()-field.time<HUD_REQUEST_WINDOW):
            return False
        changed=self.switch_party_pack_from_wheel(cid,steps,quiet=True,required_hwnd=meta['hwnd'])
        if changed and overlay.stage in (1,2) and not overlay.body_hidden:overlay.arm_fade()
        return changed

    def switch_party_pack_from_wheel(self,cid,steps,*,focus_return=None,quiet=False,required_hwnd=None):
        if not steps or cid in self.overlay_model.debug_skins:
            return False
        if self.party_pack_wheel_cid==cid:
            self.party_pack_wheel_steps+=steps
            return True
        if not self.overlay_allowed():
            return False
        def notify(message):
            if not quiet:self.status.set(message)
        if cid in self.overlay_model.pending:
            notify('패키지를 적용한 뒤 게임에서 F10을 한 번 눌러 주세요.')
            return False
        manager=self.manager
        overlay=self.overlay
        executables=tuple(self.config['game_executables'])
        meta=foreground_game(executables)
        if required_hwnd is not None and (meta is None or meta['hwnd']!=required_hwnd):return False
        restore_focus=meta is None and popup_has_focus(overlay.win)
        if restore_focus:
            meta=game_window(executables,overlay.game_meta or self.last_game)
        if meta is None:
            notify('게임 창을 활성화한 뒤 패키지를 전환해 주세요.')
            return False
        focus_return=meta['hwnd'] if restore_focus else focus_return
        sent=[]
        shown=False

        def work():
            with transaction_lock(manager.mods_path):
                if read_scope(manager.mods_path)!=manager.scope.state:
                    raise RuntimeError('스킨 적용 범위가 바뀌었습니다.')
                request=plan_switch(manager,cid,steps=steps,strict=True)
                if request is None:
                    return None
                if not window_matches(meta):
                    raise RuntimeError('게임 창 변경 · 패키지 전환 보류')
                def down():
                    manager.fast_switch_selected[(cid,request.digest)]=request.skin
                    sent.append(request)
                if request.modifiers:
                    send_switch_key(request.key,on_down=down,allow_modifiers=True)
                else:
                    if PACKAGE_MODIFIERS.intersection(WindowsKeyboard().blocked_keys()):
                        raise RuntimeError('이전 패키지입니다. RSM에서 적용 · F10을 한 번 눌러 키 설정을 갱신하세요.')
                    send_switch_key(request.key,on_down=down)
                if not sent:down()
            try:
                record_applied(manager.db,{},pack_variants={cid:{'digest':request.digest,'skin':request.skin}})
            except (OSError,ValueError) as exc:
                return str(exc)
            return None

        try:
            if restore_focus:
                focus_game(meta,executables)
            future=getattr(self,'interaction_worker',self.live_worker).submit(work)
        except (OSError,RuntimeError) as exc:
            if focus_return is not None:return_focus_from_game(overlay.win,focus_return)
            notify(f'패키지 전환 보류 · {exc}')
            return False
        self.busy=True
        self.party_pack_wheel_cid=cid

        def finish():
            nonlocal shown
            if sent and not shown:
                shown=True
                request=sent[0]
                overlay.applied_preview=None
                overlay.motion=(cid,request.skin,'back' if steps<0 else 'next',request.skin)
                overlay.refresh_content(cid,invalidate=False)
            if not future.done():
                self.root.after(16,finish)
                return
            self.busy=False
            self.party_pack_wheel_cid=None
            queued=self.party_pack_wheel_steps
            self.party_pack_wheel_steps=0
            try:
                error=future.result()
                if sent:
                    notify(f'{cid} · {display_skin(self.database,cid,sent[0].skin)}' if error is None else
                           f'패키지 전환 완료 · 기록 저장 실패 · {error}')
            except Exception as exc:
                queued=0
                notify(f'패키지 전환 보류 · {exc}')
            finally:
                if not shown and hasattr(overlay,'reset_party_swipe'):overlay.reset_party_swipe(cid)
                if queued and quiet:
                    self.field_package_step(queued,meta['hwnd'])
                elif queued and overlay.wheel_window_ready(1) and window_matches(meta):
                    if focus_return is None:
                        self.switch_party_pack_from_wheel(cid,queued)
                        return
                    if self.switch_party_pack_from_wheel(cid,queued,focus_return=focus_return):return
                if focus_return is not None and overlay.stage==1 and not overlay.body_hidden:
                    return_focus_from_game(overlay.win,focus_return)

        self.root.after(16,finish)
        return True

    def start_collection_icon_choice(self,cid,skin,reload):
        # Animate the request immediately; only the worker performs journal and database I/O.
        overlay,manager,database=self.overlay,self.manager,self.database
        changes=OverlayModel()
        self.busy=True
        self.overlay_choice_reload=False
        overlay.pending_icon_skin=(cid,skin)

        def work():
            value=choose_skin(manager,changes,cid,'select',skin)
            applies=manager.scope.applies(cid)
            try:
                saved=copy(database)
                entries=database.data['characters'].copy()
                entries[cid]=deepcopy(entries[cid])
                saved.data={**database.data,'characters':entries}
                record_applied(saved,{cid:value})
                return value,applies,entries[cid],None
            except Exception as exc:
                return value,applies,None,str(exc)

        def failed(exc):
            overlay.pending_icon_skin=None
            self.overlay_choice_reload=False
            self.party_skin_steps=None
            self.busy=False
            overlay.action_clicks.cancel()
            self.status.set(f'변경 중단: {exc}')
            overlay.refresh_content(cid)

        def finish():
            if not future.done():
                self.root.after(12,finish)
                return
            try:value,applies,entry,error=future.result()
            except Exception as exc:
                failed(exc)
                return
            reload_after=self.overlay_choice_reload
            self.overlay_choice_reload=False
            overlay.pending_icon_skin=None
            self.overlay_model.previous.update(changes.previous)
            self.overlay_model.pending.update(changes.pending)
            if entry is not None:database.data['characters'][cid].update(entry)
            overlay.skin_snapshot[cid]=value
            self.status.set(f'{cid}: {display_skin(database,cid,value)} · '+('적용 대기' if applies else '선택 저장 · 게임은 기본 스킨'))
            if error:self.status.set(f'폴더 변경 완료 · 기록 저장 실패: {error}')
            footer=getattr(overlay,'footer_text',None)
            if footer is not None and footer.winfo_exists():
                footer.configure(text=overlay.party_footer_status())
            queued=getattr(self,'party_skin_steps',None)
            self.party_skin_steps=None
            if reload_after=='closed':self._begin_overlay_reload(explicit=True,keep_closed=True)
            elif reload_after=='explicit':self._begin_overlay_reload(explicit=True)
            elif reload_after or (reload and applies):self._begin_overlay_reload()
            else:
                self.busy=False
                if queued and overlay.wheel_window_ready(1):self.step_party_skin(*queued)

        try:
            overlay.refresh_content(cid,invalidate=False)
            future=getattr(self,'interaction_worker',self.live_worker).submit(work)
        except Exception as exc:
            failed(exc)
            return False
        self.root.after(12,finish)
        return True

    def overlay_party_action(self,ids,action,skin=None,reload=False):
        if not self.overlay_allowed():return False
        quick=()
        if self.config.get('package_only'):
            ids=tuple(ids)
            quick=tuple(cid for cid in ids if self.can_quick_select(cid,action,skin))
            if quick:
                ids=tuple(cid for cid in ids if cid not in quick)
                if not ids:return self.apply_loaded_packages(quick,action,skin)
        self.busy=True
        try:
            selected,skipped=party_change(self.manager,self.overlay_model,ids,action,skin)
            applies=any(self.manager.scope.applies(cid) for cid in selected)
            label=' / '.join(f'{cid}: {display_skin(self.database,cid,value)}' for cid,value in selected.items())
            suffix='적용 대기' if applies else '선택 저장 · 게임은 기본 스킨'
            self.status.set((label+' · '+suffix if selected else '변경 가능한 스킨 없음')+(f' · 건너뜀 {skipped}명' if skipped else ''))
        except Exception as exc:
            self.status.set(f'파티 작업 중단: {exc}');self.busy=False;self.overlay.refresh_content();return False
        if quick:
            self.busy=False
            self.overlay.refresh_content()
            return self.apply_loaded_packages(quick,action,skin) or bool(selected)
        if reload and applies:self._begin_overlay_reload()
        else:self.busy=False;self.overlay.refresh_content()
        return bool(selected)

    def overlay_debug(self,ids):
        eligible=[cid for cid in ids if cid in self.overlay_model.debug_skins or self.database and self.database.data['characters'].get(cid,{}).get('excluded_skins')]
        if not eligible:return False
        active=all(cid in self.overlay_model.debug_skins for cid in eligible)
        return self.overlay_party_action(eligible,'debug_off' if active else 'debug_on')

    def _begin_overlay_reload(self,*,explicit=False,keep_closed=False):
        if not explicit and self.config.get('package_only'):
            self.busy=False
            self.status.set(self.status.get().split(' · 적용 대기')[0]+' · 적용은 F10')
            self.overlay.refresh_content()
            return
        # The popup can be clicked while the game's cursor Alt is held.
        deadline=time.monotonic()+3.0
        original=self.status.get().split(' · 적용 대기')[0]
        executables=tuple(self.config['game_executables'])
        previous=self.overlay.game_meta or self.last_game or self.overlay_model.meta
        meta=foreground_game(executables) or game_window(executables,previous)
        manager=self.manager

        def poll():
            try:
                if not (self.game.is_game_foreground() or own_foreground()):
                    raise RuntimeError('게임에서 F10을 눌러 주세요.')
                blocked=WindowsKeyboard().blocked_keys()
                if blocked:
                    if not alt_deferrable(blocked) and time.monotonic()>=deadline:
                        raise RuntimeError('키 입력 유지 중 · 게임에서 F10을 눌러 주세요.')
                    message='키를 떼면 리로드 · '+', '.join(blocked)
                    if self.status.get()!=message:action_status(self,message,keep_closed=keep_closed)
                    self.root.after(50,poll)
                    return
                # Transfer focus on the GUI thread. The worker checks it again
                # after the compatibility wait and sends/release F10.
                focus_game(meta,executables)
                def work():
                    upgraded=upgrade_active_pack_keys(manager)
                    time.sleep(RELOAD_SETTLE_SECONDS)
                    current=foreground_game(executables)
                    if not current or current['hwnd']!=meta['hwnd'] or current['pid']!=meta['pid']:
                        raise RuntimeError('게임 창 변경 · 게임에서 F10을 눌러 주세요.')
                    send_f10()
                    return original,reload_snapshot(manager),upgraded
                self.overlay_reload_future=getattr(self,'interaction_worker',self.live_worker).submit(work)
                self.reload_keeps_status_closed=keep_closed
            except Exception as exc:
                self.busy=False
                action_status(self,f'리로드 보류 · {exc}',keep_closed=keep_closed)
                self.overlay.refresh_content()
        poll()

    def _finish_overlay_reload(self):
        future=self.overlay_reload_future
        self.overlay_reload_future=None
        keep_closed=getattr(self,'reload_keeps_status_closed',False)
        self.reload_keeps_status_closed=False
        try:
            message,reloaded,upgraded=future.result()
            self.overlay_model.pending.clear()
            if upgraded:
                for cid in upgraded:
                    for key in tuple(self.overlay.party_pack_previews):
                        if key[0]==cid:self.overlay.party_pack_previews.pop(key)
            action_status(self,message+' · F10 전송'+(f' · 패키지 키 {len(upgraded)}개 갱신' if upgraded else ''),
                          keep_closed=keep_closed)
            self.save_reload_state(*reloaded,keep_closed=keep_closed)
        except Exception as exc:
            action_status(self,f'폴더 변경 상태 유지 · {exc}',keep_closed=keep_closed)
        finally:
            self.busy=False
            self.overlay.refresh_content()

    def save_reload_state(self,reloaded,pack_digests=None,*,keep_closed=False):
        try:
            if self.manager is not None:self.manager.fast_switch_selected.clear()
            record_applied(self.database,{},reloaded=reloaded,pack_digests=pack_digests)
        except Exception as exc:
            action_status(self,f'스킨 적용 기록 저장 실패 · {exc}',keep_closed=keep_closed)

    def observe_manual_reload(self,hwnd):
        if not self.manager:return
        # A reload during a folder write cannot establish which paths GIMI saw.
        if self.busy and self.party_pack_wheel_cid is None:return
        meta=foreground_game(self.config['game_executables'])
        if meta is None or meta['hwnd']!=hwnd:return
        token=(hwnd,meta.get('pid'),self.manager)
        self.manual_reload_wait=token
        deadline=time.monotonic()+.75

        def observe():
            if self.manual_reload_wait is not token:return
            foreground=foreground_game(self.config['game_executables'])
            if (time.monotonic()>deadline or self.manager is not token[2] or foreground is None
                    or (foreground['hwnd'],foreground.get('pid'))!=token[:2]):
                self.manual_reload_wait=None
                return
            if self.busy and self.party_pack_wheel_cid is not None:
                self.root.after(25,observe)
                return
            self.manual_reload_wait=None
            if self.busy:return
            self.manual_reload_future=self.interaction_worker.submit(reload_snapshot,token[2])
            self.busy=True

        observe()

    def finish_manual_reload(self):
        future=self.manual_reload_future
        self.manual_reload_future=None
        try:
            self.save_reload_state(*future.result())
            self.overlay_model.pending.clear()
        finally:
            self.busy=False
            self.overlay.refresh_content()

    def overlay_reload(self,*,explicit=True,keep_closed=False):
        if not explicit and self.config.get('package_only'):return
        if self.overlay.pending_icon_skin is not None or getattr(self,'package_switching',False):
            self.overlay_choice_reload='closed' if keep_closed else 'explicit' if explicit else True
            return
        if not self.overlay_allowed():return
        action_status(self,'리로드 요청',keep_closed=keep_closed);self.busy=True
        if keep_closed:self._begin_overlay_reload(explicit=True,keep_closed=True)
        elif explicit:self._begin_overlay_reload(explicit=True)
        else:self._begin_overlay_reload()

    def set_skin_scope(self,mode,done,*,keep_traveler=None):
        if not self.manager:raise ValueError('Mods 폴더를 먼저 지정하세요.')
        if self.busy or self.live_pending.is_set():raise ValueError('다른 작업이 끝난 뒤 변경하세요.')
        if self.overlay_model.debug_skins:raise ValueError('디버그 모드를 먼저 종료하세요.')
        scope=self.manager.scope
        if mode not in SCOPE_LABELS:raise ValueError('잘못된 스킨 적용 범위')
        same_mode=mode==scope.mode
        if same_mode and (keep_traveler is None or keep_traveler==scope.keep_traveler):
            done(scope.mode,'')
            return
        if same_mode:
            members=scope.members
        else:
            field=self.configured_field_party()
            members=()
            if mode=='party':
                members=party_members(field)
                if not members:raise ValueError('↻ 또는 F11로 실제 파티를 먼저 확인하세요.')
            elif mode=='current':
                active=self.overlay_model.tracked_active or field.get('active')
                if not active:raise ValueError('F9로 온필드 캐릭터를 먼저 확인하세요.')
                members=(active,)
        def work():
            plan=scope.prepare(mode,members,keep_traveler=keep_traveler)
            scope.execute(plan)
            return plan.changed
        self.busy=True
        self.status.set('스킨 적용 범위 변경 중…')
        try:future=self.live_worker.submit(work)
        except Exception:
            self.busy=False
            raise
        def finish():
            if not future.done():self.root.after(30,finish);return
            try:
                changed=future.result()
                self.overlay_model.pending.update(changed)
            except Exception as exc:
                self.busy=False
                message=f'스킨 적용 범위 변경 실패 · {exc}'
                self.status.set(message)
                self.overlay.refresh_content()
                done(scope.mode,message)
                return
            message='여행자 예외 설정 저장' if same_mode else '범위 변경 완료'
            reload_needed=bool(changed) or not same_mode
            if not reload_needed:self.busy=False
            self.status.set((message if same_mode else SCOPE_LABELS[scope.mode])
                            +(' · 적용 대기' if reload_needed else ''))
            self.overlay.refresh_content()
            done(scope.mode,message)
            if reload_needed:self._begin_overlay_reload()
        self.root.after(30,finish)

    def update_skin_scope_members(self,party,active):
        scope=getattr(getattr(self,'manager',None),'scope',None)
        if scope is None or not scope.restricted or (scope.mode=='current' and not active):return set()
        plan=scope.prepare(members=(active,) if scope.mode=='current' else party)
        scope.execute(plan)
        self.overlay_model.pending.update(plan.changed)
        return plan.changed

    def traveler_setting(self):
        variant=self.config.get('traveler_variant')
        name=self.config.get('traveler_hud_name','')
        return (variant if isinstance(variant,str) and variant in TRAVELER_LABELS else DEFAULT_CONFIG['traveler_variant'],
                name if isinstance(name,str) else '')

    def set_traveler_setting(self,variant,name):
        if variant not in TRAVELER_LABELS:raise ValueError('여행자 종류를 선택하세요.')
        name=name.strip()
        key=traveler_key(name)
        if name and not key:raise ValueError('HUD 이름에 글자 또는 숫자를 입력하세요.')
        names=getattr(self.database,'names',{})
        if key and any(traveler_key(k)==key and traveler_member(cid,variant)!=variant for k,cid in names.items()):
            raise ValueError('다른 캐릭터의 이름과 겹칩니다.')
        before=self.traveler_setting()
        self.config.update(traveler_variant=variant,traveler_hud_name=name)
        try:self.save_config()
        except Exception:
            self.config.update(traveler_variant=before[0],traveler_hud_name=before[1])
            raise
        model=self.overlay_model
        scope=getattr(getattr(self,'manager',None),'scope',None)
        changes=set()
        if scope is not None and scope.restricted:
            members=tuple(dict.fromkeys(traveler_member(cid,variant) for cid in scope.members))
            changes=self.update_skin_scope_members(members,members[0])
        if not model.party_manual:
            if model.selected==model.active:model.selected=traveler_member(model.selected,variant)
            model.party=list(dict.fromkeys(traveler_member(cid,variant) for cid in model.party))
            model.slots=list(dict.fromkeys(traveler_member(cid,variant) for cid in model.slots))
            for attr in ('active','tracked_active','last_confirmed_active'):
                setattr(model,attr,traveler_member(getattr(model,attr),variant))
            self.save_party()
            self.overlay.refresh_content()
        if changes and model.party_manual:self.overlay.refresh_content()
        self.status.set(f'여행자 설정 저장 · {TRAVELER_LABELS[variant]}'+(' · F10 적용 대기' if changes else ''))

    def party_record(self,key):
        items=self.config.get(key,{})
        if self.database is None or not isinstance(items,dict):
            return {}
        data=items.get(str(self.database.mods_path.resolve()),{})
        return data if isinstance(data,dict) else {}

    def put_party_record(self,key,data):
        items=self.config.get(key,{})
        path=str(self.database.mods_path.resolve())
        updated=dict(items) if isinstance(items,dict) else {}
        updated[path]=data
        before=self.config.get(key)
        self.config[key]=updated
        try:
            self.save_config()
        except Exception:
            if before is None:self.config.pop(key,None)
            else:self.config[key]=before
            raise

    def saved_field_members(self):
        return party_members(self.configured_field_party())

    def configured_field_party(self):
        record=self.party_record('field_party_by_mods')
        variant,_=self.traveler_setting()
        members=party_members(record)
        mapped=[traveler_member(cid,variant) for cid in members]
        if len(mapped)!=len(set(mapped)):return {}
        return dict(record,party=mapped,active=traveler_member(record.get('active'),variant))

    def remember_field_party(self,members,active):
        record=self.party_record('field_party_by_mods')
        if active is None and record.get('active') in members:active=record['active']
        stamp=self.overlay_model.party_stamp
        if (tuple(members)==party_members(record) and record.get('active')==active
                and record.get('party_stamp')==stamp):
            return
        self.put_party_record('field_party_by_mods',{
            'party':list(members),'active':active,'party_stamp':stamp})

    def remember_field_active(self,active):
        record=self.party_record('field_party_by_mods')
        if active!=record.get('active'):
            self.put_party_record('field_party_by_mods',dict(record,active=active))

    def restore_last_field_party(self):
        if not self.overlay_allowed():return
        data=self.configured_field_party()
        label='마지막 필드 파티 불러옴'
        if not party_members(data):
            previous=self.config.get('overlay_party',{})
            if isinstance(previous,dict) and previous.get('path')==str(self.database.mods_path.resolve()):
                data=previous
                label='마지막 팝업 편성 불러옴'
        if not restore_party(self.overlay_model,data):
            self.status.set('불러올 파티 편성이 없습니다.')
            return
        self.save_party()
        self.status.set(label)
        self.overlay.refresh_content()

    def party_stash_ready(self):
        data=self.party_record('popup_party_stash_by_mods')
        return bool(data.get('ready') and party_members(data))

    def toggle_party_stash(self):
        if not self.overlay_allowed():return
        try:
            if self.party_stash_ready():
                data=self.party_record('popup_party_stash_by_mods')
                self.put_party_record('popup_party_stash_by_mods',dict(data,ready=False))
                restore_party(self.overlay_model,data)
                self.save_party()
                self.status.set('보관한 팝업 편성 꺼냄')
            else:
                data=party_snapshot(self.overlay_model)
                if not party_members(data):
                    self.status.set('보관할 팝업 편성이 없습니다.')
                    return
                self.put_party_record('popup_party_stash_by_mods',dict(data,ready=True))
                self.status.set('팝업 편성 보관 완료')
        except OSError as exc:
            self.status.set(f'파티 편성 저장 실패 · {exc}')
        self.overlay.refresh_content()

    def save_party(self):
        if not self.database:return
        data=party_snapshot(self.overlay_model)
        data['path']=str(self.database.mods_path.resolve())
        before=self.config.get('overlay_party',{})
        if isinstance(before,dict) and all(data[key]==before.get(key) for key in ('path','party','active')):
            return
        self.config['overlay_party']=data
        try:self.save_config()
        except OSError:self.status.set('팝업 파티 저장 실패')

    def manual_select(self,cid,*,announce=True,persist=True):
        if not self.overlay_allowed():return False
        select_party(self.overlay_model,cid)
        self.overlay.refresh_content(invalidate=False)
        if persist:self.save_party()
        if announce:self.finish_manual_select(cid)
        return True

    def finish_manual_select(self,cid):
        if self.overlay_model.active==cid:
            self.status.set(f'캐릭터 지정 · {cid} (UI)')

    def manual_cycle(self,delta,reorder=False):
        if not self.overlay_allowed():return
        cid=cycle_party(self.overlay_model,delta,reorder)
        if cid:self.save_party();self.status.set(f'캐릭터 {"배치 이동" if reorder else "지정"} · {cid} (UI)');self.overlay.refresh_content(invalidate=False)

    def manual_assign(self,cid,slot):
        if not self.overlay_allowed():return
        if self.overlay_model.debug_skins:self.status.set("디버그 모드를 종료한 뒤 파티를 변경하세요.");return
        try:
            assign_party(self.overlay_model,cid,slot)
            self.save_party()
            label='캐릭터 지정' if slot is None else '파티 지정'
            self.status.set(f'{label} · {cid} (UI)')
            self.overlay.refresh_content()
        except Exception as exc:self.status.set(str(exc))

    def repeat_alt_navigation(self,pressed,now,*,alt,other_modifiers):
        if self.alt_navigation_repeat is None:return
        action,stage,due=self.alt_navigation_repeat
        if (not alt or other_modifiers or not pressed(ALT_NAVIGATION_KEYS[action])
                or self.navigation_mode!='character' or self.overlay.stage!=stage
                or not self.overlay_model.selected or not self.overlay_allowed()
                or not self.overlay.window_input_ready()
                or not (self.game.is_game_foreground() or own_foreground())):
            self.alt_navigation_repeat=None
            return
        if now>=due:
            self.overlay.activity()
            self.overlay.navigate(action,alt=True)
            self.alt_navigation_repeat=(action,stage,now+NAVIGATION_REPEAT_INTERVAL)

    def arrow_tick(self):
        # Non-consuming polling only while the game owns focus. Tk handles its own focused arrows.
        try:
            self.hotkeys.overlay_wheel=self.overlay.wheel_route()
            last=self.last_game
            self.hotkeys.package_wheel_game=(last.get('hwnd') if last and not self.overlay.capture_hidden else None)
            keys=[('left',0x25),('up',0x26),('right',0x27),('down',0x28)]
            u=ctypes.windll.user32
            def pressed(key):return bool(u.GetAsyncKeyState(key)&0x8000)
            down={a for a,k in keys if pressed(k)};now=time.monotonic()
            grave=pressed(0xc0)
            was_grave=self.backtick_down
            self.backtick_down=grave
            alt=pressed(0x12)
            other_modifiers=any(pressed(k) for k in (0x10,0x11,0x5b,0x5c))
            modified=alt or other_modifiers
            self.repeat_alt_navigation(pressed,now,alt=alt,other_modifiers=other_modifiers)
            if grave and not was_grave and not modified:
                if self.game.is_game_foreground() or (own_foreground() and self.overlay.navigation_key_focus()):
                    self.overlay_hotkey('toggle_mode',now)
            old=getattr(self,'arrow_down',set());self.arrow_down=down
            if (not down or modified or not self.overlay_allowed() or self.overlay.stage<1
                    or self.overlay.body_hidden or not self.game.is_game_foreground()):
                self.arrow_repeat={}
            else:
                repeats=getattr(self,'arrow_repeat',{});self.arrow_repeat={a:v for a,v in repeats.items() if a in down}
                for a,_ in keys:
                    if a not in down:continue
                    if a not in old or (a in repeats and now>=repeats[a]):
                        self.overlay.activity();self.overlay.arrow(a)
                        self.arrow_repeat[a]=now+(NAVIGATION_REPEAT_DELAY if a not in old else NAVIGATION_REPEAT_INTERVAL)
                        break
        except (AttributeError,OSError,tk.TclError):pass
        finally:self.root.after(35,self.arrow_tick)

    def random_timer_seconds(self):
        return timer_seconds(self.config)

    def random_timer_scope(self):
        scope=self.config.get('global_random_scope')
        return scope if isinstance(scope,str) and scope in TIMER_SCOPES else DEFAULT_CONFIG['global_random_scope']

    def configure_random_timer(self,enabled,seconds,scope='party',*,quiet=False):
        if scope not in TIMER_SCOPES:raise ValueError('잘못된 타이머 변경 범위')
        configured=timer_seconds(dict(self.config,global_random_seconds=int(seconds)))
        options={'global_random_enabled':bool(enabled),'global_random_seconds':configured,
                 'global_random_scope':scope,'global_random_quiet':bool(quiet)}
        before={key:self.config.get(key,DEFAULT_CONFIG[key]) for key in options}
        self.config.update(options)
        try:self.save_config()
        except OSError:
            self.config.update(before)
            raise
        self.global_due=time.monotonic()+configured

    def finish_timer(self,outcome):
        now=time.monotonic()
        start=getattr(self,'timer_started',None)
        self.timer_started=None
        if outcome in TIMER_COMPLETED or outcome=='no_change':
            self.global_due=max(now,(now if start is None else start)+self.random_timer_seconds())
        else:self.global_due=now+3

    def global_tick(self):
        enabled=self.config.get('global_random_enabled')
        try:
            if (enabled and time.monotonic()>=self.global_due
                    and self.overlay_allowed() and not self.overlay_model.debug_skins
                    and self.game.is_game_foreground()):
                self.enqueue_live(self.random_timer_scope(),timer=True)
        finally:
            remaining=round((self.global_due-time.monotonic())*1000) if enabled else 1000
            self.root.after(max(60,min(1000,remaining)),self.global_tick)

    def overlay_global(self,mode):
        # Explicit whole-catalog operations from Settings.
        if self.busy or self.live_pending.is_set() or not self.manager or (self.overlay.editor and self.overlay.editor.winfo_exists()):return
        if self.overlay_model.debug_skins:
            self.status.set("디버그 모드를 먼저 종료하세요.")
            return
        quick=()
        ids=None
        if self.config.get('package_only') and mode!='mark':
            entries=self.manager.db.data['characters']
            quick=tuple(cid for cid in entries if self.can_quick_select(cid,mode))
            if quick:
                ids=entries.keys()-set(quick)
                if not ids:return self.apply_loaded_packages(quick,mode,from_settings=True)
        self.busy=True;deferred_reload=False
        try:
            if ids is None:count,skipped=global_change(self.manager,self.overlay_model,mode)
            else:count,skipped=global_change(self.manager,self.overlay_model,mode,ids=ids)
            label={'mark':'활성 스킨 최우선 저장','preferred':'전역 최우선','random':'전역 랜덤','default':'전역 기본'}[mode]
            message=f'{label} · {count}명'+(f' · 제외 {skipped}명' if skipped else '')
            self.status.set(message+(' · F10 적용 대기' if mode!='mark' else ''))
            if not quick and mode!='mark' and count and self.overlay_model.pending:
                deferred_reload=True
                self._begin_overlay_reload()
        except Exception as exc:self.status.set(f'전역 작업 중단: {exc}');deferred_reload=False
        finally:
            if not deferred_reload:self.busy=False;self.overlay.refresh_content()
        if quick:self.apply_loaded_packages(quick,mode,from_settings=True)

    def overlay_flag(self,cid,skin,flag):
        self.overlay.action_clicks.cancel()
        if not self.overlay_allowed():return
        if cid in self.overlay_model.debug_skins:
            self.status.set('디버그 모드를 종료한 뒤 분류를 수정하세요.');return
        try:
            if flag=='exclude':
                adding,changed,replacement=exclude_skin(self.manager,self.overlay_model,cid,skin)
                self.status.set(f'{cid}: {display_skin(self.database,cid,skin)} · 제외 {"설정" if adding else "해제"}'+(f' · {display_skin(self.database,cid,replacement)} 적용 대기' if changed else ''))
            else:
                toggle_flag(self.database,cid,skin,flag);touch(self.database,cid,skin,edited=time.time_ns());self.status.set(f'{cid}: {display_skin(self.database,cid,skin)} · 최우선 설정 저장')
        except Exception as exc:self.status.set(str(exc))
        self.overlay.refresh_content()

    def random_current(self):
        self.run_operation("random", "current")

    def restore(self, mode, scope):
        if self.busy: return
        if not messagebox.askyesno(
            "스킨 복구",
            "선택한 범위의 스킨을 복구할까요?"
        ):
            return

        self.run_operation(mode, scope)

    def close(self):
        self.cancel_party_sync()
        if self.busy:
            self.status.set("작업 종료 후 프로그램을 닫아주세요.")
            return
        if self.overlay_model.debug_skins:
            try:party_change(self.manager,self.overlay_model,list(self.overlay_model.debug_skins),"debug_off")
            except Exception as exc:self.status.set(f"디버그 스킨 복구 실패: {exc}");return
        if self.overlay.party_hover_job is not None:self.save_party()
        if self.tray_icon is not None:self.tray_icon.close()
        if self.mods_watch is not None:self.mods_watch.close()
        self.hotkeys.stop()
        self.field_input=None
        self.field_worker.shutdown(wait=True,cancel_futures=True)
        self.live_worker.shutdown(wait=True,cancel_futures=True)
        self.interaction_worker.shutdown(wait=True,cancel_futures=True)
        # Cancel scheduled Tk callbacks before destroying their interpreter.
        try:
            for job in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.tk.call("after", "cancel", job)
        except tk.TclError:
            pass
        self.root.destroy()


def run_gui():
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError,OSError):
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    run_gui()
