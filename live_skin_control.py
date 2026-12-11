"""Read-only recognition followed by an explicit transactional commit gate."""
import time
from concurrent.futures import CancelledError
from ocr_release_policy import check_deadline, RecognitionTimeout
from transaction_manager import TransactionManager, read_scope as stored_skin_scope, transaction_lock
from overlay_catalog import display_skin
from overlay_model import current_skin
from skin_manager import NoRandomCandidate
from reload_input import (HOTKEY_RELOAD_SETTLE_SECONDS, RELOAD_SETTLE_SECONDS,
                          PACKAGE_MODIFIERS, ReloadDeliveryUncertain, ModifierBlocked)
from game_detector import game_identity
from fast_switch import active_packs, is_pack_name, known_pack, pack_member_names, plan_switch, selected_variant


def window_matches(meta):
    import win32gui, win32process, psutil
    try:
        hwnd=win32gui.GetForegroundWindow()
        if hwnd!=meta['hwnd'] or win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):return False
        _,pid=win32process.GetWindowThreadProcessId(hwnd)
        if pid!=meta['pid'] or psutil.Process(pid).name().casefold()!=meta['exe'].casefold():return False
        l,t,r,b=win32gui.GetClientRect(hwnd)
        return list(win32gui.ClientToScreen(hwnd,(l,t))+win32gui.ClientToScreen(hwnd,(r,b)))==meta['client_rect_screen']
    except Exception:
        return False


def make_detector():
    from app_paths import aliases_file, layout_dir, names_file
    from party_detector import PartyDetector

    detector=PartyDetector(directory=layout_dir(), names_path=names_file(), aliases_path=aliases_file())
    detector.multi_scale_hud=True
    detector.warmup(detection=False)
    return detector


LIVE_BUDGETS = {'current': 2.5, 'party': 4.0}
SYNC_BUDGET = 5.0
TIMER_ATTEMPT_BUDGET = 12.0


def execute_live(detector,manager,executables,scope,send_reload,*,
                 check_window=window_matches,budget=None,event=None,reload_wait=None,
                 key_snapshot=None,observe_only=False,saved_party=None,foreground_meta=None,
                 timer=False,cancel_check=None,on_hud_ready=None,traveler_identity=None,
                 saved_active=None,send_switch=None,hud_evidence=None,allow_name_cache=False,package_only=False):
    catalog_apply=scope=='all' and timer and not observe_only
    if scope not in ('party','current') and not catalog_apply:raise ValueError('잘못된 인식 범위')
    stored_on_field=scope=='current' and bool(saved_active) and not observe_only
    stored_apply=catalog_apply or stored_on_field or (scope=='party' and bool(saved_party) and not observe_only)
    if detector is None and not stored_apply:
        raise ValueError('라이브 인식기가 필요합니다.')
    start=time.monotonic()
    deadline=start+(budget if budget is not None else LIVE_BUDGETS.get(scope,float('inf')))
    fast=None
    if event is not None:event.update(outcome='stopped',committed=False,reload_sent=False)
    def keys():
        return list(key_snapshot()) if key_snapshot else []
    if detector is not None:
        detector.engine.deadline=deadline
        if cancel_check is not None:
            previous_cancel=getattr(detector.engine,'cancel_check',None)
            detector.engine.cancel_check=cancel_check
    def phase(value):
        if event is not None:event['phase']=value
    phase('skin_plan' if stored_apply else 'initial_hud_ocr')
    def release_inputs(meta,waiting_phase='modifier_wait'):
        nonlocal deadline
        phase(waiting_phase)
        started=time.monotonic()
        waited=reload_wait(meta)
        if waited:
            deadline+=time.monotonic()-started
            if detector is not None:detector.engine.deadline=deadline
        return waited
    def failed(message):
        if cancel_check is not None:cancel_check()
        if event is not None:event['reason']=message
        return message
    try:
        if cancel_check is not None:cancel_check()
        read_scope=scope
        if stored_apply:
            report={'scope':scope,'capture_meta':foreground_meta,'on_field':saved_active if stored_on_field else None}
            if scope=='party':report.update(party=list(saved_party),party_count=len(saved_party))
            if event is not None and not catalog_apply:
                event['used_saved_active' if stored_on_field else 'used_saved_party']=True
        else:
            from realtime_ocr import RealtimeRecognition
            fast=getattr(detector,'realtime',None)
            if fast is None:fast=detector.realtime=RealtimeRecognition(detector,retain_frames=False)
            configure_traveler=getattr(fast,'set_traveler_identity',None)
            if traveler_identity is not None and configure_traveler is not None:
                configure_traveler(*traveler_identity)
            if scope=='current' and saved_party is not None and not saved_party:
                read_scope='party'
            force_ocr=(observe_only and not allow_name_cache) or (saved_party is not None and not saved_party)
            options={'on_hud_ready':on_hud_ready} if on_hud_ready is not None else {}
            if read_scope=='current' and not (timer or observe_only):
                options['render_assist']=True
            report,_=fast.capture_live(executables,read_scope,force_ocr=force_ocr,**options)
            if (reload_wait is not None and report.get('reason_code') and keys() and foreground_meta
                    and release_inputs(foreground_meta,'modifier_wait_hud')):
                phase('initial_hud_ocr')
                report,_=fast.capture_live(executables,read_scope,force_ocr=force_ocr,**options)
            if (scope=='current' and saved_party and not report.get('reason_code')
                and (active:=report.get('on_field')) and active not in saved_party):
                first_meta=report.get('capture_meta')
                phase('party_refresh')
                read_scope='party'
                report,_=fast.capture_live(executables,'party',force_ocr=True)
                if (report.get('reason_code') or report.get('on_field')!=active
                    or report.get('capture_meta')!=first_meta):
                    return failed('새 파티 확인 보류 · HUD가 보일 때 다시 시도하세요.')
                if event is not None:event['party_auto_refreshed']=True
        check_deadline(deadline)
        if report.get('reason_code') or not report.get('capture_meta') or (scope=='current' and not report.get('on_field')):
            if event is not None:event['reason_code']=report.get('reason_code')
            return failed('취소: '+report.get('reason','현재 게임 화면을 확인할 수 없습니다.'))
        if foreground_meta is not None and game_identity(report['capture_meta']) != game_identity(foreground_meta):
            return failed('게임 창 변경 · 적용 보류')
        full_party=report.get('party') if read_scope=='party' else None
        if read_scope=='party' and (not full_party or len(full_party)!=report.get('party_count')
                                   or len(set(full_party))!=len(full_party)):
            return failed('파티 구성 검증 부족')
        if full_party and scope=='current' and report['on_field'] not in full_party:
            return failed('현재 파티에서 온필드를 확인하지 못했습니다.')
        phase('skin_plan')
        if catalog_apply:ids=tuple(manager.db.data['characters'])
        elif scope=='party':ids=full_party
        else:ids=(report['on_field'],)
        operations=[];selected={};skipped={};before={};planned_folders={}
        skin_scope=getattr(manager,'scope',None)
        ranged=skin_scope is not None and skin_scope.restricted
        scope_plan=None
        switches=[]
        if not observe_only:
            packs=active_packs(manager) if send_switch is not None else {}
            if len(ids)>1:
                packs={cid:pack for cid,pack in packs.items() if pack.address is not None}
            for cid in ids:
                if cid not in manager.db.data['characters']:
                    skipped[cid]='스킨 미등록'
                    continue
                random_options={}
                if cid in packs:
                    quick=plan_switch(manager,cid,packs[cid])
                    if quick is not None:
                        switches.append(quick)
                        continue
                    if timer or package_only:
                        skipped[cid]='패키지 안에 다른 스킨 없음'
                        continue
                    random_options['avoid']=selected_variant(manager,cid,packs[cid])
                entry=manager.db.data['characters'][cid]
                if entry.get('overlay_loaded_pack_digest')=='reload-required':
                    skipped[cid]='패키지 변경 완료 · F10 대기'
                    continue
                if timer and (package_only or is_pack_name(entry.get('overlay_reloaded_skin'))):
                    skipped[cid]='로드된 전환 가능 패키지 없음'
                    continue
                folders=None if ranged else manager.get_folders(cid)
                try:
                    if ranged:
                        saved=skin_scope.saved(cid)
                        saved_pack=next((name for name in saved or () if is_pack_name(name)),None)
                        if (skin_scope.mode=='current' and scope=='current'
                                and cid not in skin_scope.members and saved_pack
                                and known_pack(manager,cid,saved_pack) is not None):
                            name=saved_pack
                        else:
                            name=manager.scoped_random(cid,allow_default=timer,**random_options)
                        ops=[]
                    elif timer:
                        ops,name=manager.plan_random(cid,folders=folders,allow_default=True)
                    else:
                        ops,name=manager.plan_random(cid,folders=folders,**random_options)
                except NoRandomCandidate:
                    skipped[cid]='다른 스킨 없음'
                    continue
                if ops or ranged:
                    before[cid]=current_skin(manager,cid,folders=folders)
                    if folders is not None:planned_folders[cid]=set(folders)
                    operations.extend(ops)
                    selected[cid]=name
            if ranged and (not package_only or (not timer and selected)):
                members=skin_scope.members
                if skin_scope.mode=='current' and report.get('on_field'):
                    members=(report['on_field'],)
                elif skin_scope.mode=='party' and full_party:
                    members=full_party
                elif skin_scope.mode=='party' and timer and scope=='current' and saved_party:
                    members=saved_party
                scope_plan=skin_scope.prepare(members=members,choices=selected,preserve_excluded=True)
                operations=scope_plan.operations
                planned_folders=scope_plan.folders
        meta=report['capture_meta']
        check_deadline(deadline)
        inverse=[(source.parent/target,source.name) for source,target in operations]
        pending=getattr(fast,'pending',None)
        can_wait=bool((operations or switches) and reload_wait is not None)
        requires_release=bool((operations and not package_only) or any(not request.modifiers for request in switches))

        def switch_blockers():
            held=keys()
            return held if requires_release else [key for key in held if key not in PACKAGE_MODIFIERS]

        def rollback_folders():
            if scope_plan is not None:skin_scope.undo(scope_plan)
            else:TransactionManager.execute(inverse,root=manager.mods_path)

        def send_packs():
            phase('fast_switch')
            sent={}
            if event is not None:event['fast_switches']=sent
            try:
                for request in switches:
                    if not check_window(meta):
                        raise RuntimeError('게임 창 변경 · 남은 패키지 전환 보류')
                    if request.modifiers and PACKAGE_MODIFIERS.intersection(keys()):
                        send_switch(request.key,allow_modifiers=True)
                    else:
                        send_switch(request.key)
                    manager.fast_switch_selected[(request.character,request.digest)]=request.skin
                    sent[request.character]={'digest':request.digest,'skin':request.skin}
            except (ModifierBlocked, ReloadDeliveryUncertain, RuntimeError) as exc:
                if event is not None:event['outcome']='fast_switch_partial' if sent else 'fast_switch_uncertain'
                return str(exc)
            return None

        while True:
            if can_wait and (requires_release or (switches and switch_blockers())) and release_inputs(meta):
                if any(set(manager.get_folders(cid))!=folders for cid,folders in planned_folders.items()):
                    return failed('키 해제 대기 중 스킨 폴더가 바뀌었습니다. 다시 시도하세요.')
            if not stored_apply:phase('live_verification')
            if stored_apply:
                verification={'ok':True}
            else:
                if pending is not None:fast.pending=pending
                if hud_evidence is None:
                    verification=fast.verify_live(report,executables)
                else:
                    verification=fast.verify_live(report,executables,hud_evidence=hud_evidence)
            check_deadline(deadline)
            if verification.get('ok') is not True:
                return failed(verification.get('reason','재검증 실패'))
            active=verification.get('on_field',report.get('on_field'))
            if scope=='current' and active!=report['on_field']:
                return failed('변경 전 온필드가 바뀌었습니다.')
            if full_party and set(verification.get('party',full_party) or ())!=set(full_party):
                return failed('변경 전 파티 구성이 바뀌었습니다.')
            phase('commit_gate')
            if cancel_check is not None:cancel_check()
            if not check_window(meta):
                return failed('게임 창 변경 · 적용 보류')
            if event is not None:
                event.update(verified=not stored_apply,party=verification.get('party',full_party),
                             on_field=active,party_count=report.get('party_count'),
                             active_slot=verification.get('active_slot',report.get('active_slot')),
                             meta=meta,selected=selected,before=before,skipped=skipped,
                             keep_party=saved_party is not None and read_scope=='current',
                             scope_changes=scope_plan.changed if scope_plan is not None else ())
                if verification.get('field_source'):event['field_source']=verification['field_source']
                if verification.get('migoto_assisted'):event['migoto_assisted']=True
            if observe_only:
                if event is not None:event['outcome']='observed'
                if read_scope=='current':return f'{active} 온필드 확인'
                return f'현재 파티 {len(full_party)}명 갱신'
            if switches:
                phase('fast_switch')
                with transaction_lock(manager.mods_path):
                    ready=active_packs(manager)
                    if (any((pack:=ready.get(request.character)) is None or pack.digest!=request.digest
                            or pack.modifiers!=request.modifiers
                            or request.skin not in pack_member_names(manager,request.character,pack) for request in switches)
                            or (skin_scope is not None and stored_skin_scope(manager.mods_path)!=skin_scope.state)):
                        return failed('빠른 전환 묶음이 바뀌었습니다. 다시 시도하세요.')
                    if not check_window(meta):return failed('게임 창 변경 · 적용 보류')
                    held=switch_blockers()
                    if held:
                        if can_wait:continue
                        raise ModifierBlocked(held,key='패키지 전환')
                    if not operations or package_only:
                        error=send_packs()
                        if error:return failed(error)
                        if not operations and (not package_only or scope_plan is None or not scope_plan.pending):
                            if event is not None:event['outcome']='fast_switch_sent'
                            detail=' / '.join(f'{request.character} · {request.skin}' for request in switches)
                            return detail+' · 빠른 전환 키 전송'
            if package_only and (operations or (scope_plan is not None and scope_plan.pending)):
                if not check_window(meta):return failed('게임 창 변경 · 적용 보류')
                phase('folder_transaction')
                if scope_plan is not None:skin_scope.execute(scope_plan)
                else:TransactionManager.execute(operations,root=manager.mods_path)
                if event is not None:
                    event.update(committed=True,outcome='selection_pending' if operations else 'selection_saved')
                prefix=f'패키지 {len(switches)}명 전환 · ' if switches else ''
                return prefix+f'스킨 {len(selected)}명 '+('F10 적용 대기' if operations else '선택 저장')
            if not operations:
                if scope_plan is not None and scope_plan.pending:
                    skin_scope.execute(scope_plan)
                    if timer and selected:
                        if event is not None:event.update(outcome='selection_saved',committed=True)
                        return f'{len(selected)}명 스킨 선택 저장'
                if event is not None:event['outcome']='no_change'
                return '변경할 스킨 없음' + (' · ' + ' / '.join(f'{cid}: {why}' for cid,why in skipped.items()) if skipped else '')
            summary=' / '.join(f'{cid}: {display_skin(manager.db,cid,skin)}' for cid,skin in selected.items()) or '스킨 적용 범위 갱신'
            if skipped:summary+=f' · 유지 {len(skipped)}명'
            blocked=keys()
            if blocked:
                if can_wait:continue
                raise ModifierBlocked(blocked)
            phase('folder_transaction')
            if scope_plan is not None:skin_scope.execute(scope_plan)
            else:TransactionManager.execute(operations,root=manager.mods_path)
            # Live hotkeys start with the game focused and the rename already committed.
            time.sleep(RELOAD_SETTLE_SECONDS if timer else HOTKEY_RELOAD_SETTLE_SECONDS)
            if not check_window(meta):
                rollback_folders()
                return failed('게임 창 변경 · 폴더 복구 완료')
            if switches:
                # These packages use persistent variables. F10 saves and restores the selections.
                error=send_packs()
                if error:
                    rollback_folders()
                    return failed(error+' · 일반 스킨 변경 복구')
                if not check_window(meta):
                    rollback_folders()
                    return failed('게임 창 변경 · 일반 스킨 변경 복구')
            phase('reload')
            try:
                held=keys()
                if held:raise ModifierBlocked(held)
                send_reload()
            except ReloadDeliveryUncertain as exc:
                if event is not None:event.update(committed=True,outcome='reload_uncertain')
                # A successful DOWN may already have triggered reload.
                return failed(summary+' / 폴더 변경 유지, F10 전달 불확실: '+str(exc)+' / F10 수동 확인 필요')
            except Exception as exc:
                rollback_folders()
                if isinstance(exc,ModifierBlocked):
                    if can_wait and not switches:continue
                    return failed(str(exc)+" / 폴더 복구 완료")
                raise
            if event is not None:event.update(committed=True,reload_sent=True,outcome='reload_sent')
            return summary+' / F10 전송 완료 (게임 리로드 확인 필요)'
    except CancelledError:
        raise
    except ModifierBlocked as exc:
        return failed(str(exc))
    except RecognitionTimeout:
        return failed('인식 시간 초과 · 다시 시도하세요.')
    except PermissionError as exc:
        return failed(f'Mods 폴더에 쓸 수 없습니다. 실행 권한과 파일 잠금을 확인하세요. · {exc}')
    except Exception as exc:
        if fast is not None:fast.invalidate()
        return failed('작업 중단: '+str(exc))
    finally:
        if detector is not None:
            detector.engine.deadline=None
            if cancel_check is not None:detector.engine.cancel_check=previous_cancel
        if fast is not None:
            fast.discard_pending()
            detector.initial_frames=[]
            detector.shadow_frames=[]
