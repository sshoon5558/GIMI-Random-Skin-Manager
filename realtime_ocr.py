"""Latency-first HUD recognition. No writes to Mods, no synthesized input.
Single frame first; one selective retry; session cache requires fresh visual evidence.
"""
import time
import math
import unicodedata
from dataclasses import dataclass, replace

import cv2
import numpy as np
from rapidfuzz.distance import Levenshtein
from game_detector import game_identity
from ocr_release_policy import check_deadline
from ocr_shadow import scores
from hud_visuals import slot_visual, translucent_match, word_overlap
from party_detector import (normalize, crop, contrast_text, text_line_rects,
    recognize_direct, recognize_adaptive_band, adaptive_band, recognize_bbox,
    reading_order, white_text_mask)
from ocr_backend import capture_party
from ocr_geometry import expand_capture
from app_paths import user_file
from overlay_catalog import TRAVELER_NAMES, portrait_asset, portrait_index
from ocr_portraits import PortraitDB
from migoto_onfield import PROFILE_NAME, recent_onfield
from traveler_identity import GENERIC_TRAVELER, traveler_member

# Provisional acceptance thresholds, not calibrated probabilities.
FILTER = .65
CACHE_PORTRAIT = .99
CACHE_MASK = .70
VERIFY_PORTRAIT = .96
VERIFY_MASK = .80
VERIFY_PORTRAIT_WITH_MASK = .72


@dataclass(frozen=True)
class Evidence:
    cid: str
    name: str
    text: str
    score: float
    kind: str
    strong: bool

    def as_dict(self):
        return {'character_id':self.cid, 'korean':self.name, 'text':self.text,
                'confidence':self.score, 'match_kind':self.kind, 'strong':self.strong}


class NameIndex:
    def __init__(self, names, *, exact_only=None, traveler_aliases=()):
        self.names=names
        self.traveler_aliases=frozenset(traveler_aliases)
        self.entries=[(k,unicodedata.normalize('NFD',k),v) for k,v in names.items()]
        self.exact_only=getattr(names,'exact_only',frozenset()) if exact_only is None else exact_only

    def match(self, text, score):
        if not math.isfinite(score) or not FILTER <= score <= 1: return None
        key=normalize(text)
        # A clipped/misread edge glyph can appear as a literal vertical bar.
        # Restrict repair to one explicit edge marker and at least four complete
        # Hangul syllables. Never guess short names or user aliases.
        raw=unicodedata.normalize('NFKC',text).strip()
        if raw.count('|')==1 and (raw.startswith('|') or raw.endswith('|')):
            body=raw.strip('|').strip()
            if score>=.98 and len(body)>=4 and all('가'<=c<='힣' for c in body):
                candidates={}
                for k,_,(name,cid) in self.entries:
                    if len(k)==len(body)+1 and (k[1:]==body if raw.startswith('|') else k[:-1]==body):
                        candidates.setdefault(cid,[]).append((k,name))
                if len(candidates)==1 and body not in self.names:
                    cid,entries=next(iter(candidates.items()))
                    if all(k not in self.exact_only for k,_ in entries):
                        return Evidence(cid,entries[0][1],text,score,'edge',True)
            # An explicit damaged glyph must not silently become a shorter name.
            return None
        if key in self.names:
            name,cid=self.names[key]
            threshold=.94 if len(key)<=2 or key in self.exact_only else .80
            # Short names/aliases need more evidence; never autocorrect aliases.
            if score < (.80 if len(key)<=2 or key in self.exact_only else FILTER):return None
            return Evidence(cid,name,text,score,'exact',score>=threshold)
        if len(key)<3 or score<.75 or not all('가'<=c<='힣' for c in key):return None
        query=unicodedata.normalize('NFD',key)
        distances={}; eligible={}
        for k,nfd,(name,cid) in self.entries:
            dist=Levenshtein.distance(query,nfd)
            distances[cid]=min(dist,distances.get(cid,dist))
            if len(k)!=len(key) or dist!=1 or not all('가'<=c<='힣' for c in k):
                continue
            if k in self.traveler_aliases and score>=.87:
                eligible[cid]=(name,'traveler_jamo')
            elif k not in self.exact_only:
                eligible[cid]=(name,'jamo')
        if len(eligible)!=1:return None
        cid,(name,kind)=next(iter(eligible.items()))
        if any(d<3 for other,d in distances.items() if other!=cid):return None
        # Even a unique typo match requires corroboration, not a forced nearest name.
        return Evidence(cid,name,text,score,kind,False)


def choose(evidence, *, cross_frame=False):
    if not evidence or len({e.cid for e in evidence})!=1:return None
    best=max(evidence,key=lambda e:(e.kind=='exact',e.score))
    # Two distinct preprocessing passes of a long, uniquely matched one-jamo
    # typo may corroborate within one frame even if the raw strings differ.
    # NameIndex already requires unique one-jamo candidates and a runner-up gap.
    same_frame_jamo=(best.kind=='jamo' and len(normalize(best.text))>=4 and
        sum(e.kind=='jamo' and e.score>=.80 and len(normalize(e.text))>=4 for e in evidence)>=2)
    if any(e.strong for e in evidence) or (len(evidence)>=2 and (best.kind=='exact' or cross_frame or same_frame_jamo)):
        return best
    return None


def read_slot(engine, image, index, retry=False):
    """Usually one recognition call, never the expensive full detector loop."""
    mask,contrast=contrast_text(image)
    rects=text_line_rects(mask,keep_words=retry)
    band=adaptive_band(mask) if not rects else None
    evidence=[]; details=[]
    if rects:
        views=[('contrast',contrast),('mask',255-mask)]
        if retry:views.reverse()
        methods=[(label,lambda v=v:recognize_direct(engine,cv2.cvtColor(v,cv2.COLOR_GRAY2BGR),rects)) for label,v in views]
        if retry and len(rects)==1:
            y=rects[0][1];h=rects[0][3]
            methods.append(('wide_line',lambda:recognize_adaptive_band(
                engine,contrast,(max(0,y-4),min(image.shape[0],y+h+4)))))
    elif band is not None:
        views=[('adaptive_contrast',contrast),('adaptive_color',image)]
        if retry:views.reverse()
        methods=[(label,lambda v=v:recognize_adaptive_band(engine,v,band)) for label,v in views]
    else:
        # Right-aligned calibrated name box; preserve the entire name.
        methods=[('full_color',lambda:recognize_bbox(engine,image,[0,0,image.shape[1],image.shape[0]])),
                 ('full_contrast',lambda:recognize_bbox(engine,contrast,[0,0,image.shape[1],image.shape[0]]))]
    for label,fn in methods:
        lines,elapsed=fn(); lines=reading_order(lines)
        text=''.join(l['text'] for l in lines)
        score=min((float(l['score']) for l in lines),default=0.)
        e=index.match(text,score)
        # Two-line names must be complete exact names; no fuzzy fragment joins.
        if len(lines)>1 and (not e or e.kind!='exact' or any(len(normalize(l['text']))<2 for l in lines)):e=None
        details.append({'method':label,'joined':text,'score':score if math.isfinite(score) else None,'seconds':elapsed,'matched':e.cid if e else None,'match_kind':e.kind if e else None})
        if e:evidence.append(e)
        if len({e.cid for e in evidence})>1:break
        if choose(evidence):break
    return evidence,details


def name_crop(hud, slot, active, *, recover=False):
    row=hud[1][slot-1]
    base=row['name']
    rect=row.get('name_active',base) if active else base
    if not recover:return crop(hud[0],rect)
    x,y,w,h=rect
    left=max(0,x-h//2)
    top=max(0,min(y,base[1])-6)
    bottom=min(hud[0].shape[0],max(y+h,base[1]+base[3])+6)
    # The right edge borders the active arrow or portrait. Expand away from it.
    return crop(hud[0],(left,top,x+w-left,bottom-top))


def portrait(image, slot, active):
    x,y,_,_=slot['number']; left=x-(160 if active else 150); top=y-24
    if min(left,top)<0:return None
    p=image[top:top+68,left:left+80]
    if p.shape!=(68,80,3) or float(np.std(cv2.cvtColor(p,cv2.COLOR_BGR2GRAY)))<12:return None
    return p.copy()


def portrait_score(a,b):
    if a is None or b is None:return None
    v=float(cv2.matchTemplate(a,b,cv2.TM_CCOEFF_NORMED)[0,0])
    return v if math.isfinite(v) else None


def same_identity(old_portrait, old_feature, new_portrait, new_feature):
    p=portrait_score(old_portrait,new_portrait)
    s=scores(old_feature,new_feature)
    mask=s['mask_iou'] if s else None
    # A shared backdrop can dominate the portrait score on faded HUDs.
    ok=(p is not None and mask is not None and
        ((p>=VERIFY_PORTRAIT and mask>=CACHE_MASK)
         or (p>=VERIFY_PORTRAIT_WITH_MASK and mask>=VERIFY_MASK)))
    return ok,{'portrait':p,'mask_iou':mask}


def cross_role_match(old, new):
    score = portrait_score(old.portrait, new.portrait)
    return (score is not None and score >= .995 and word_overlap(old,new) >= .88)


class RealtimeRecognition:
    def __init__(self, detector, *, capture=capture_party, clock=time.monotonic, retain_frames=True):
        self.d = detector
        self.capture = capture
        self.clock = clock
        self.index = NameIndex(detector.names)
        self.cache = {}
        self.context = None
        self.pending = None
        self.last_report = None
        self.retain_frames = retain_frames
        self.cache_checks = []
        self.capture_checks = []
        self.traveler_db = None
        self.traveler_identity = (None,'')
        from pathlib import Path
        import json
        base = json.loads((Path(__file__).resolve().parent / 'ocr_layout' / 'layout.json').read_text(encoding='utf-8'))
        layout = getattr(detector, 'layout', {})
        self.vertical_crop_safe = (layout.get('size') == base['size'] and
            layout.get('slots') == base['slots'] and list(layout.get('roi', [])) == [.65, 0, 1, 1])

    def set_traveler_identity(self,variant,hud_name):
        if self.traveler_identity==(variant,hud_name):
            return
        self.traveler_identity=(variant,hud_name)
        if variant in TRAVELER_NAMES:
            names=dict(self.d.names)
            exact=set(getattr(self.d.names,'exact_only',()))
            traveler_aliases=set()
            for label in ('여행자','남행자','Traveler','Traveller',hud_name):
                key=normalize(label)
                if key and (key not in names or traveler_member(names[key][1],variant)==variant):
                    names[key]=(label,variant)
                    exact.add(key)
                    traveler_aliases.add(key)
            self.index=NameIndex(names,exact_only=exact,traveler_aliases=traveler_aliases)
        else:
            self.index=NameIndex(self.d.names)
        self.invalidate()

    def configured_evidence(self,evidence):
        variant=self.traveler_identity[0]
        if variant not in TRAVELER_NAMES:return evidence
        return [replace(item,cid=variant,name=TRAVELER_NAMES[variant])
                if traveler_member(item.cid,variant)==variant else item for item in evidence]

    def invalidate(self):
        self.cache.clear()
        self.context = None
        self.discard_pending()

    def discard_pending(self):
        self.pending = None

    def _grab(self, executables, frames, raw_frame=None):
        if getattr(self.d.engine,"cancel_check",None):self.d.engine.cancel_check()
        check_deadline(self.d.engine.deadline)
        broad=self.d.layout['roi'];start=time.monotonic()
        # Only the calibrated 16:9 layout has a proven bounded vertical search.
        # Keep original dimensions and coordinates for the detector/cache.
        def choose_roi(size):
            w,h=size
            if self.vertical_crop_safe and abs(w/h-16/9)<.012:return [.65,.10,1.,.78]
            return broad
        im,meta=self.capture(choose_roi if self.capture is capture_party else broad,executables)
        actual=list(meta.get('roi',broad));pixels=im.shape[0]*im.shape[1]; grab_ms=(time.monotonic()-start)*1000
        compact=actual!=list(broad)
        if compact:im,meta=expand_capture(im,meta,broad)
        hud=self.d.inspect_hud(im)
        # Ambiguous/non-standard recovery always sees the complete original ROI.
        if compact and (not hud[1] or not hud[6] or hud[7].get('geometry',{}).get('mode')!='height'):
            del im, hud
            full,full_meta=self.capture(broad,executables)
            if full_meta!=meta:raise RuntimeError("축소 캡처 후 게임 창 변경")
            im,meta=full,full_meta;hud=self.d.inspect_hud(im)
            fallback=True
        else:fallback=False
        self.capture_checks.append({'roi':actual,'pixels':pixels,'grab_ms':round(grab_ms,2),'fallback_full':fallback})
        if frames is not None:frames.append((im,meta))
        if raw_frame is not None:raw_frame[:]=[im]
        if getattr(self.d.engine,"cancel_check",None):self.d.engine.cancel_check()
        check_deadline(self.d.engine.deadline)
        return hud,meta

    @staticmethod
    def state(hud, meta, scope):
        slots, active = hud[1], hud[6]
        if not slots or len(slots) not in (1, 2, 3, 4):
            return None
        if scope == 'current' and active not in range(1, len(slots)+1):
            return None
        return meta, len(slots), active if scope == 'current' else None

    def visuals(self, hud, slot):
        active = hud[6]
        roles = (False, True) if active is None else (slot == active,)
        return {role: f for role in roles
                if (f := slot_visual(hud[0], hud[1][slot-1], role, white_text_mask)) is not None}

    def reference_match(self, role, ref, visuals):
        for observed_role, candidate in visuals.items():
            if role == observed_role:
                comparison = scores(ref.raw, candidate.raw)
                if comparison and comparison['portrait'] >= CACHE_PORTRAIT and comparison['mask_iou'] >= CACHE_MASK:
                    return 'pixels'
            elif cross_role_match(ref, candidate):
                return 'cross_role'
            if translucent_match(ref,candidate):
                return 'translucent_edges'
        return None

    def cached(self, visuals, slot):
        candidates = {}
        methods = set()
        for (cid, role), (evidence, ref) in self.cache.items():
            method = self.reference_match(role, ref, visuals)
            if method:
                candidates[cid] = evidence
                methods.add(method)
        self.cache_checks.append({'slot': slot, 'candidates': sorted(candidates), 'methods': sorted(methods),
                                  'reason': 'hit' if len(candidates) == 1 else 'ambiguous' if candidates else 'miss'})
        return next(iter(candidates.values())) if len(candidates) == 1 else None

    def same_slot(self, old, new):
        for role, ref in old.items():
            if role in new:
                candidate = new[role]
                if same_identity(ref.portrait, ref.raw, candidate.portrait, candidate.raw)[0] or translucent_match(ref,candidate):
                    return True
            if (not role) in new and (cross_role_match(ref,new[not role]) or translucent_match(ref,new[not role])):
                return True
        return False

    def traveler_portrait(self, hud, slot, *, explicit=True):
        root = user_file('character_portraits')
        if self.traveler_db is None:
            index = portrait_index(root)
            names = {name: cid for cid, name in TRAVELER_NAMES.items()}
            paths = {cid: path for cid, name in TRAVELER_NAMES.items()
                     if (path := portrait_asset(index, cid, name, names)) is not None}
            self.traveler_db = PortraitDB(root, TRAVELER_NAMES, selected_paths=paths)
        if self.traveler_db.entries.keys() != TRAVELER_NAMES.keys():
            return None
        active = hud[6]
        check_deadline(self.d.engine.deadline)
        match = self.traveler_db.search(hud[0], hud[1][slot-1],
                                        active=slot == active if active is not None else None)
        cid = match['candidate']
        if cid not in TRAVELER_NAMES:
            return None
        mode = match['mode']
        best = match['gray_top'][0] if mode == 'gray' else match['top'][0]
        if not explicit and (mode != 'color' or best['score'] < .92 or match['margin'] < .14):
            return None
        cid=self.traveler_identity[0] or cid
        return Evidence(cid, TRAVELER_NAMES[cid], '', best['score'], 'portrait', True)

    def current_render_hint(self, evidence):
        exact=[item for item in evidence if item.kind=='exact' and item.cid not in TRAVELER_NAMES]
        if not exact:return None
        deadline=getattr(self.d.engine,'deadline',None)
        now=time.monotonic()
        # Reserve time for the normal commit-time HUD check and read OCR first.
        if deadline is not None and deadline-now<.16:return None
        budget=now+.04
        hint=recent_onfield(user_file(PROFILE_NAME),deadline=budget)
        best=max(exact,key=lambda item:item.score)
        return best if hint==best.cid else None

    def capture_live(self, executables, scope, *, force_ocr=False, on_hud_ready=None, render_assist=False):
        d = self.d
        d.initial_frames = []
        d.shadow_frames = []
        self.discard_pending()
        self.cache_checks = []
        self.capture_checks = []
        start = self.clock()
        report = {'scope': scope, 'party': None, 'on_field': None, 'party_count': None,
                  'active_slot': None, 'mode': 'realtime', 'frames': [], 'attempts_by_slot': {},
                  'cache_hits': 0, 'cache_checks': self.cache_checks, 'capture_checks': self.capture_checks}
        self.last_report = report

        def failure(code, reason):
            report.update(reason_code=code, reason=reason, total_seconds=self.clock()-start)
            return report, d.initial_frames

        previous_state = None
        accepted = {}
        weak = {}
        traveler_votes = {}
        traveler_unresolved = False
        def vote_for_traveler(hud,slot,visual,*,explicit=False,allowed=()):
            identity=self.traveler_portrait(hud,slot,explicit=explicit)
            previous=traveler_votes.pop(slot,None)
            if identity is None or (allowed and allowed!={identity.cid}):return None
            if previous is not None and previous.cid==identity.cid:return (identity,'portrait',visual)
            traveler_votes[slot]=identity
            return None
        for attempt in range(2):
            hud, meta = self._grab(executables, d.initial_frames if self.retain_frames else None)
            state = self.state(hud, meta, scope)
            report.update(capture_meta=meta, hud_diagnostics=hud[7])
            # References come from canonical HUD coordinates. A resized client
            # (or another party size) can still match a fresh canonical crop.
            context = game_identity(meta)
            if context != self.context:
                self.invalidate()
                self.context = context
            if state is None:
                if previous_state is not None or attempt:
                    return failure('hud_layout', '게임 HUD 또는 온필드 확인 실패')
                del hud
                continue
            if previous_state is not None and state != previous_state:
                return failure('hud_changed', '인식 중 게임 창 또는 대상 슬롯 변경')
            if previous_state is None and on_hud_ready is not None:
                on_hud_ready()
            previous_state = state
            _, count, _ = state
            active = hud[6]
            wanted = range(1, count+1) if scope == 'party' else (active,)
            seen = {}
            for slot in wanted:
                check_deadline(d.engine.deadline)
                visual = self.visuals(hud, slot)
                prior = accepted.get(slot)
                if prior is not None and self.same_slot(prior[2], visual):
                    if prior[0].cid not in TRAVELER_NAMES:
                        seen[slot] = (prior[0], prior[1], visual)
                        continue
                cached = None if force_ocr else self.cached(visual, slot)
                if cached is not None:
                    if self.traveler_identity[0] or cached.cid not in TRAVELER_NAMES or self.confirms_traveler(hud, slot, cached.cid):
                        seen[slot] = (cached, 'cache', visual)
                        continue
                recover=bool(attempt)
                evidence, details = read_slot(d.engine, name_crop(hud,slot,slot==active,recover=recover),
                                              self.index, retry=bool(attempt))
                if active is None and not choose(evidence):
                    extra, other = read_slot(d.engine,name_crop(hud,slot,True,recover=recover),
                                             self.index,retry=bool(attempt))
                    # The crops overlap. Repeated weak text is still from the same frame.
                    if choose(extra):evidence=extra
                    elif not evidence:evidence=extra
                    details+=other
                evidence=self.configured_evidence(evidence)
                report['attempts_by_slot'].setdefault(slot, []).extend(details)
                generic = any(normalize(item['joined']) in GENERIC_TRAVELER
                              and (item['score'] or 0) >= .80 for item in details)
                old_evidence, old_visual = weak.get(slot, ([], {}))
                if old_evidence and not self.same_slot(old_visual, visual):
                    old_evidence = []
                combined = old_evidence + evidence
                generic |= any(normalize(item.cid) in GENERIC_TRAVELER for item in combined)
                combined = [item for item in combined if normalize(item.cid) not in GENERIC_TRAVELER]
                twins = {item.cid for item in combined if item.cid in TRAVELER_NAMES}
                configured=self.traveler_identity[0] is not None
                if not combined or (not configured and (generic or twins)):
                    traveler_unresolved |= bool(generic or twins)
                    if not (set(item.cid for item in combined)-TRAVELER_NAMES.keys()):
                        match=vote_for_traveler(hud,slot,visual,explicit=bool(generic or twins),allowed=twins)
                        if match is not None:seen[slot]=match
                        continue
                if len({e.cid for e in combined}) > 1:
                    return failure('name_conflict', '이름 후보 충돌')
                match = choose(combined, cross_frame=bool(old_evidence and evidence))
                if match is not None:
                    seen[slot] = (match, 'ocr', visual)
                elif render_assist and scope=='current' and attempt and visual and (assisted:=self.current_render_hint(evidence)):
                    seen[slot] = (assisted, 'migoto', visual)
                elif evidence:
                    weak[slot] = (combined, visual)
            accepted = seen
            report['frames'].append({'party_count': count, 'active_slot': active,
                'rows': [{'slot': slot, 'source': accepted[slot][1], 'name': accepted[slot][0].as_dict()}
                         for slot in accepted]})
            if len(accepted) != len(wanted):
                del hud
                continue
            ids = [data[0].cid for data in accepted.values()]
            if len(ids) != len(set(ids)):
                return failure('duplicate', '파티 이름 중복')
            if len(set(ids) & TRAVELER_NAMES.keys()) > 1:
                return failure('traveler_uncertain', '같은 파티에서 Traveler 후보가 서로 충돌합니다.')
            report.update(party=ids if scope == 'party' else None,
                          on_field=accepted[active][0].cid if active in accepted else None,
                          party_count=count, active_slot=active, confirmed_slots=list(wanted),
                          cache_hits=sum(data[1] == 'cache' for data in accepted.values()),
                          captures=attempt+1, total_seconds=self.clock()-start)
            self.pending = (state, accepted, report)
            return report, d.initial_frames
        missing=[str(slot) for slot in wanted if slot not in accepted] if previous_state is not None else []
        slots=', '.join(missing)
        if traveler_unresolved:
            return failure('traveler_uncertain', f'여행자 이름 또는 초상화 확인 보류 · {slots}번 슬롯')
        return failure('name_uncertain', f'캐릭터 이름 확인 실패 · {slots}번 슬롯' if slots else '현재 슬롯의 캐릭터를 확인할 수 없습니다.')

    def confirms_traveler(self, hud, slot, cid):
        evidence = self.traveler_portrait(hud, slot)
        return evidence is not None and evidence.cid == cid

    def verify_live(self, report, executables, *, hud_evidence=None):
        if self.pending is None or self.pending[2] is not report:
            return {'ok': False, 'reason': '검증 참조 없음'}
        state, accepted, _ = self.pending
        self.discard_pending()
        scope = report['scope']
        frames=self.d.shadow_frames if self.retain_frames else None
        raw=[] if hud_evidence is not None else None
        def grab():
            if raw is None:return self._grab(executables,frames)
            return self._grab(executables,frames,raw_frame=raw)
        hud, meta = grab()
        observed=self.state(hud,meta,scope)
        deadline=self.d.engine.deadline
        # One more capture for a single missing marker on an otherwise intact
        # HUD. A confirmed switch, conflicting indicators or lost HUD still stop.
        if (scope=='current' and observed is None and meta==state[0] and hud[1]
                and len(hud[1])==state[1] and hud[4] is None and hud[5] is None
                and (deadline is None or deadline-time.monotonic()>=.09)):
            del hud
            hud,meta=grab()
            observed=self.state(hud,meta,scope)
        if observed != state:
            return {'ok': False, 'reason': '변경 전 HUD 또는 대상 슬롯 변경'}
        active = hud[6]
        matches = {}
        latest = {}
        reread_used = False
        for slot in accepted:
            visual = self.visuals(hud, slot)
            candidates = []
            for old_slot, (evidence, source, reference) in accepted.items():
                if source=='migoto':
                    if old_slot==slot and self.same_slot(reference,visual):
                        found,_=read_slot(self.d.engine,name_crop(hud,slot,True,recover=True),self.index,retry=True)
                        found=self.configured_evidence(found)
                        if found and all(item.cid==evidence.cid for item in found):
                            exact=[item for item in found if item.kind=='exact']
                            if any(item.strong for item in exact) or self.current_render_hint(exact):
                                candidates.append((evidence,source))
                    continue
                if old_slot == slot and source == 'ocr':
                    match = self.same_slot(reference, visual)
                else:
                    match = any(self.reference_match(role, old, visual) for role, old in reference.items())
                if match:
                    candidates.append((evidence, source))
            if any(item.cid in TRAVELER_NAMES and (not self.traveler_identity[0] or item.kind=='portrait')
                   for item,_ in candidates):
                identity = self.traveler_portrait(hud, slot)
                candidates = [(item,source) for item,source in candidates
                              if item.cid not in TRAVELER_NAMES or (self.traveler_identity[0] and item.kind!='portrait') or
                              (identity is not None and item.cid == identity.cid)]
            elif (not candidates and accepted[slot][0].cid in TRAVELER_NAMES
                  and (not self.traveler_identity[0] or accepted[slot][1]=='portrait')):
                identity=self.traveler_portrait(hud,slot,explicit=False)
                if identity is not None and identity.cid==accepted[slot][0].cid:
                    candidates.append((identity,'portrait'))
            if not candidates:
                previous, source, old = accepted[slot]
                role = slot == active
                comparison = scores(old[role].raw, visual[role].raw) if role in old and role in visual else None
                deadline = self.d.engine.deadline
                time_left = deadline is None or deadline-time.monotonic() >= .12
                current_retry = (active is not None and not reread_used and source == 'ocr'
                                 and comparison and comparison['portrait'] >= .72 and comparison['mask_iou'] >= .70)
                if time_left and (scope=='party' or current_retry):
                    reread_used = True
                    fresh, _ = read_slot(self.d.engine,name_crop(hud,slot,role),
                                         self.index,retry=scope=='party')
                    if scope=='party' and not fresh:
                        fresh, _ = read_slot(self.d.engine,name_crop(hud,slot,role,recover=True),
                                             self.index,retry=True)
                    evidence=self.configured_evidence(fresh)
                    checked=choose(evidence)
                    if (scope=='party' and previous.kind=='traveler_jamo' and evidence
                            and all(item.cid==previous.cid for item in evidence)):
                        checked=choose([previous,*evidence],cross_frame=True)
                    if checked is not None and checked.cid == previous.cid:
                        candidates.append((checked,'ocr'))
            if len(candidates) != 1:
                reason='변경 전 캐릭터 화면이 일치하지 않습니다.'
                if scope=='party':reason+=f' · {slot}번 슬롯'
                return {'ok': False, 'reason': reason, 'slot': slot}
            evidence, source = candidates[0]
            matches[slot] = evidence.cid
            latest[slot] = (evidence, source, visual)
        if len(set(matches.values())) != len(matches):
            return {'ok': False, 'reason': '변경 전 파티 구성 중복'}
        # Only fresh, verified OCR can establish a reusable reference. A hit
        # never moves the reference toward a noisy image.
        if active is not None:
            for slot, (evidence, source, visual) in latest.items():
                role = slot == active
                if source in ('ocr','portrait') and role in visual:
                    self.cache[(evidence.cid, role)] = (evidence, visual[role])
        while len(self.cache) > 16:
            del self.cache[next(iter(self.cache))]
        if raw and active in matches:hud_evidence(raw[0],meta,hud,self.d)
        return {'ok': True, 'mode': 'realtime', 'cache_hits': report['cache_hits'],
                'migoto_assisted':any(source=='migoto' for _,source,_ in latest.values()),
                'field_source':latest[active][1] if active in latest else None,
                'party': list(matches.values()) if scope == 'party' else None,
                'active_slot': active, 'on_field': matches.get(active)}
