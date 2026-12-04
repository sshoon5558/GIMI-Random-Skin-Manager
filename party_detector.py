"""HUD geometry and OCR primitives shared by live recognition."""
import json
import time
import unicodedata
from pathlib import Path

import cv2
import numpy as np
from ocr_backend import make_engine, read_image
from ocr_runtime import OCRRuntime
from ocr_alignment import find_alignment, shift_slots
from ocr_geometry import height_canvas, width_canvas, source_bounds, covered, same_physical_hud, find_geometry
from ocr_geometry_cache import GeometryCache
from traveler_identity import TRAVELER_NAMES

ROOT = Path(__file__).resolve().parent


def normalize(text):
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


class NameMap(dict):
    exact_only = frozenset()


def load_names(path, aliases_path=None):
    raw = json.loads(path.read_text(encoding='utf-8-sig'))
    # Do not alter the user's shared database; correct the known OCR mapping here.
    raw['이파'] = 'Ifa'
    raw.setdefault('네페르', 'Nefer')
    raw.setdefault('라우마', 'Lauma')
    for cid,name in TRAVELER_NAMES.items():
        raw.setdefault(name,cid)
    raw.pop('바이칼', None)
    names = NameMap({normalize(k): (k, v) for k, v in raw.items()})
    aliases_path = Path(aliases_path) if aliases_path is not None else path.with_name('character_aliases.json')
    exact_only = set()
    if aliases_path.exists():
        aliases = json.loads(aliases_path.read_text(encoding='utf-8-sig'))
        if not isinstance(aliases, dict):
            raise ValueError('character_aliases.json은 JSON 객체여야 합니다.')
        for name, cid in aliases.items():
            key = normalize(name)
            if cid == 'Traveler' and cid not in raw.values():
                # The old generic ID cannot identify either twin on its own.
                continue
            if not key or cid not in ('Traveler', 'Aether', 'Lumine', 'Wanderer') or cid not in raw.values():
                raise ValueError(f'잘못된 사용자 별칭: {name!r}')
            if key in names:
                if names[key][1] != cid:
                    raise ValueError(f'공식 이름과 별칭 충돌: {name!r}')
                continue
            names[key] = (name, cid)
            exact_only.add(key)
    # HUD wrapping and cropping can leave one distinct word of a multipart name.
    records = {cid: (name, cid) for name, cid in raw.items()}
    for cid, words in (
        ('Yumemizuki Mizuki', ('유메미즈키', '미즈키')),
        ('Kujou Sara', ('사라',)),
        ('Kuki Shinobu', ('시노부',)),
    ):
        if cid not in records:
            continue
        for word in words:
            key = normalize(word)
            if key not in names:
                names[key] = records[cid]
                exact_only.add(key)
    names.exact_only = frozenset(exact_only)
    return names


def crop(image, rect):
    x, y, w, h = map(int, rect)
    if min(x,y) < 0 or min(w,h) < 1 or x+w > image.shape[1] or y+h > image.shape[0]:
        raise ValueError(f'Invalid ROI: {rect}')
    return image[y:y+h, x:x+w]


def local_hud_score(area, template):
    """Match glyph detail after removing low-frequency background changes."""
    if min(template.shape) < 13:
        return -1.
    signal = area.astype(np.float32)
    reference = template.astype(np.float32)
    signal -= cv2.GaussianBlur(signal,(0,0),2.5)
    reference -= cv2.GaussianBlur(reference,(0,0),2.5)
    # Exclude the glyph-box boundaries, keeping the same search coordinates.
    signal = signal[4:-4,4:-4]
    reference = reference[4:-4,4:-4]
    if reference.std() < 4.:
        return -1.
    _, score, _, (x,y) = cv2.minMaxLoc(cv2.matchTemplate(signal,reference,cv2.TM_CCOEFF_NORMED))
    h,w=reference.shape
    if signal[y:y+h,x:x+w].std() < 4. or not np.isfinite(score):
        return -1.
    # Keep the same geometry checks and require a strong match on this route.
    return float(score) if score >= .90 else -1.


def arrow_score(image, template):
    a = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    b = cv2.cvtColor(template, cv2.COLOR_BGR2GRAY)
    if a.shape[0] < b.shape[0] or a.shape[1] < b.shape[1] or b.std() < 5:
        return -1.0
    score = float(np.max(cv2.matchTemplate(a,b,cv2.TM_CCOEFF_NORMED)))
    return score if score >= .82 else max(score,local_hud_score(a,b))


def choose_active(scores, threshold, margin):
    if not 1 <= len(scores) <= 4 or not np.isfinite(scores).all():
        return None
    if len(scores) == 1:
        return 1 if scores[0] >= threshold else None
    order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
    a,b = order[:2]
    if scores[a] < threshold or scores[b] >= threshold or scores[a]-scores[b] < margin:
        return None
    return a+1


def reading_order(lines):
    """Group boxes by vertical overlap, then read each row left to right."""
    groups = []
    for line in sorted(lines, key=lambda l: l['center'][1]):
        ys = [p[1] for p in line['box']]
        height = max(1., max(ys)-min(ys))
        cy = line['center'][1]
        if groups and abs(cy-groups[-1][0]) <= .45*min(height, groups[-1][1]):
            groups[-1][2].append(line)
        else:
            groups.append((cy, height, [line]))
    return [line for _,_,group in groups for line in sorted(group,key=lambda l:l['center'][0])]


def contrast_text(image):
    """Extract bright strokes relative to local background, not absolute white."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13,13))
    local = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, kernel)
    peak = float(np.percentile(local, 98))
    threshold = max(12., peak*.35)
    mask = (local >= threshold).astype(np.uint8)*255
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    clean = np.zeros_like(mask)
    h,w = mask.shape
    for j in range(1,n):
        x,y,cw,ch,area = stats[j]
        # Ignore components cut by the left/right edge (adjacent HUD icons).
        if area >= 6 and ch >= 3 and x > 0 and x+cw < w:
            clean[labels==j] = 255
    if peak < 12:
        return clean, np.full_like(gray,255)
    # A grayscale alternative keeps soft stroke edges for the recognizer.
    contrast = 255 - np.clip(local.astype(np.float32)*255/max(peak,12),0,255).astype(np.uint8)
    return clean, contrast


def white_text_mask(image):
    return contrast_text(image)[0]


def text_line_rects(mask, *, keep_words=False):
    h,w = mask.shape
    occupied = np.count_nonzero(mask,axis=1) >= 3
    runs=[]
    for y,yes in enumerate(occupied):
        if yes:
            if runs and y-runs[-1][1] <= 2:
                runs[-1][1]=y+1
            else:
                runs.append([y,y+1])
    rects=[]
    for y1,y2 in runs:
        if not 12 <= y2-y1 <= 48:
            continue
        xx=np.flatnonzero(np.any(mask[y1:y2]>0,axis=0))
        if not len(xx) or xx[-1]-xx[0] < 8:
            continue
        # Name labels are right-aligned. Ignore detached noise far left.
        groups=np.split(xx,np.where(np.diff(xx)>16)[0]+1)
        groups=[g for g in groups if len(g)>=3]
        if not groups or groups[-1][-1] < w-22:
            continue
        xx=groups[-1]
        first=xx[0]
        if keep_words:
            gap=min(36,max(16,y2-y1))
            for group in reversed(groups[:-1]):
                if first-group[-1]>gap or group[-1]-group[0]<8:break
                first=group[0]
        left=max(0,int(first)-4);right=min(w,int(xx[-1])+5)
        # Padding is added after slicing, without pulling in the next line.
        rects.append([left,y1,right-left,y2-y1])
    return rects if 1 <= len(rects) <= 2 else []


def recognize_direct(engine, image, rects):
    lines=[]; start=time.perf_counter()
    for x,y,w,h in rects:
        view=crop(image,[x,y,w,h])
        view=cv2.copyMakeBorder(view,5,5,7,7,cv2.BORDER_CONSTANT,value=(255,255,255))
        view=cv2.resize(view,None,fx=2,fy=2,interpolation=cv2.INTER_CUBIC)
        result=engine(view,use_det=False,use_cls=False,use_rec=True)
        texts=getattr(result,'txts',None); scores=getattr(result,'scores',None)
        if texts is None or scores is None or len(texts)!=1 or len(scores)!=1:
            return [], time.perf_counter()-start
        lines.append({'text':str(texts[0]),'score':float(scores[0]),
                      'center':[x+w/2,y+h/2], 'box':[[x,y],[x+w,y],[x+w,y+h],[x,y+h]]})
    return lines,time.perf_counter()-start


def adaptive_band(mask):
    """Estimate a single line from relative row occupancy in the right 75%."""
    h, w = mask.shape
    counts = np.count_nonzero(mask[:, w//4:], axis=1)
    smooth = np.convolve(counts, [.25, .5, .25], mode='same')
    peak = float(smooth.max())
    if peak < 6:
        return None
    threshold = max(3., peak * .27)
    runs = []
    for y, yes in enumerate(smooth >= threshold):
        if yes:
            if runs and y - runs[-1][1] <= 3:
                runs[-1][1] = y + 1
            else:
                runs.append([y, y+1])
    plausible = [(a,b) for a,b in runs if 12 <= b-a <= 48]
    if len(plausible) != 1 or any(b-a > 48 for a,b in runs):
        return None
    a,b = plausible[0]
    return max(0,a-5), min(h,b+5)


def recognize_adaptive_band(engine, image, band):
    """Full-width single-line crop with the diagnostic tool's exact padding."""
    top, bottom = band
    h, w = image.shape[:2]
    view = image[top:bottom, :]
    if view.ndim == 2:
        view = cv2.cvtColor(view, cv2.COLOR_GRAY2BGR)
    view = cv2.resize(view, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    view = cv2.copyMakeBorder(view, 8, 8, 12, 12, cv2.BORDER_REPLICATE)
    start = time.perf_counter()
    result = engine(view, use_det=False, use_cls=False, use_rec=True)
    elapsed = time.perf_counter()-start
    texts, scores = getattr(result, 'txts', None), getattr(result, 'scores', None)
    if texts is None or scores is None or len(texts) != 1 or len(scores) != 1:
        return [], elapsed
    return [{'text':str(texts[0]), 'score':float(scores[0]),
             'center':[w/2,(top+bottom)/2],
             'box':[[0,top],[w,top],[w,bottom],[0,bottom]]}], elapsed


def recognize_bbox(engine, image, rect):
    x,y,w,h=rect
    view=crop(image,rect)
    if view.ndim==2: view=cv2.cvtColor(view,cv2.COLOR_GRAY2BGR)
    view=cv2.resize(view,None,fx=2,fy=2,interpolation=cv2.INTER_CUBIC)
    view=cv2.copyMakeBorder(view,4,4,4,4,cv2.BORDER_REPLICATE)
    start=time.perf_counter()
    result=engine(view,use_det=False,use_cls=False,use_rec=True)
    texts,scores=getattr(result,'txts',None),getattr(result,'scores',None)
    elapsed=time.perf_counter()-start
    if texts is None or scores is None or len(texts)!=1 or len(scores)!=1: return [],elapsed
    return [{'text':str(texts[0]),'score':float(scores[0]),'center':[x+w/2,y+h/2],
             'box':[[x,y],[x+w,y],[x+w,y+h],[x,y+h]]}],elapsed


def number_brightness(image):
    return float(np.median(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)))


def choose_dark_number(scores, min_gap=30., min_other=225.):
    if not 2 <= len(scores) <= 4 or not np.isfinite(scores).all():
        return None
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    a, b = order[:2]
    if scores[b] < min_other or scores[b] - scores[a] < min_gap:
        return None
    return a+1


def normalize_capture_size(image, size):
    """Normalize proportional captures; refuse different aspect ratios."""
    w, h = image.shape[1], image.shape[0]
    bw, bh = map(int, size)
    if min(w, h, bw, bh) <= 0:
        raise ValueError('잘못된 캡처 또는 보정 크기입니다.')
    if (w, h) == (bw, bh):
        return image
    aspect_error = abs((w / h) / (bw / bh) - 1.)
    if aspect_error > .01:
        raise RuntimeError(f'캡처 화면비 불일치: 실제 {w}x{h}, 보정 {bw}x{bh}, '
                           f'화면비 차이 {aspect_error:.2%}. '
                           'ocr_debug의 원본 이미지와 capture.json을 확인하세요.')
    print(f'캡처 크기 보정: {w}x{h} -> {bw}x{bh} (화면비 차이 {aspect_error:.2%})', flush=True)
    interpolation = cv2.INTER_AREA if w >= bw and h >= bh else cv2.INTER_CUBIC
    return cv2.resize(image, (bw, bh), interpolation=interpolation)


def slots_for_count(layout, count):
    """Center N rows around the calibrated four-row HUD's center."""
    if count not in (1, 2, 3, 4):
        raise ValueError('Invalid party count')
    base = layout['slots']
    if len(base) != 4 or not all('number' in row for row in base):
        raise ValueError('4인 기준 번호 ROI가 필요합니다.')
    step = (base[-1]['number'][1] - base[0]['number'][1]) / 3
    dy = round((4-count) * step / 2)
    return [{key: [x, y+dy, w, h] for key, (x,y,w,h) in row.items()}
            for row in base[:count]]


def number_template_score(gray, rect, template):
    x,y,w,h = rect
    # Small rounding errors due to proportional resize/centering are expected.
    area = gray[max(0,y-5):y+h+5, max(0,x-3):x+w+3]
    if area.shape[0] < template.shape[0] or area.shape[1] < template.shape[1]:
        return -1.
    scores = cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED)
    _,score,_,loc = cv2.minMaxLoc(scores)
    tx,ty=loc
    sample=area[ty:ty+template.shape[0],tx:tx+template.shape[1]]
    raw=float(score) if sample.std() >= 10 and np.isfinite(score) else -1.
    return raw if raw >= .85 else max(raw,local_hud_score(area,template))


def infer_party_layout(image, layout, templates):
    """Validate sequential digit glyphs, not brightness alone. No OCR here."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    candidates=[]; diagnostics={}
    for n in (1,2,3,4):
        slots=slots_for_count(layout,n)
        scores=[number_template_score(gray,row['number'],templates[i]) for i,row in enumerate(slots)]
        diagnostics[str(n)]=scores
        if min(scores) >= .85:
            candidates.append((n,slots))
    # Never prefer a smaller party just because a larger one is partially read.
    if len(candidates)!=1:
        return None, diagnostics
    n, slots=candidates[0]
    # Reject other layouts with strong partial evidence at positions outside
    # the selected rows (e.g. a temporarily occluded member of a 4-person HUD).
    for m in (1,2,3,4):
        if m==n:
            continue
        for row,score in zip(slots_for_count(layout,m),diagnostics[str(m)]):
            if score>=.85 and all(abs(row['number'][1]-r['number'][1])>10 for r in slots):
                return None,diagnostics
    return slots, diagnostics


class PartyDetector:
    def __init__(self, directory=ROOT/'ocr_layout', names_path=ROOT/'character_names.json', engine=None, aliases_path=None):
        if (directory/'layout.json').stat().st_size > 128*1024:
            raise ValueError('HUD 레이아웃 파일이 너무 큽니다.')
        self.layout = json.loads((directory/'layout.json').read_text(encoding='utf-8'))
        width,height=self.layout['size']
        left,top,right,bottom=self.layout['roi']
        if (not all(type(n) is int and 1 <= n <= 6144 for n in (width,height))
                or width*height > 12_000_000 or not (0 <= left < right <= 1 and 0 <= top < bottom <= 1)
                or len(self.layout['slots']) != 4):
            raise ValueError('HUD 레이아웃 크기 또는 범위가 잘못되었습니다.')
        self.template = read_image(directory/'arrow.png')
        self.number_templates = [cv2.cvtColor(read_image(directory/'number_templates'/f'g{i}.png'), cv2.COLOR_BGR2GRAY) for i in range(1,5)]
        self.names = load_names(names_path, aliases_path)
        self.engine = OCRRuntime(make_engine() if engine is None else engine)
        self.shadow_frames = []
        self.initial_frames = []
        self.dynamic_hud = True
        self.multi_scale_hud = False
        self.geometry_cache = False
        self._geometry_cache = GeometryCache()

    def warmup(self, detection=False):
        sample = np.full((80,320,3),255,np.uint8)
        cv2.putText(sample,'OCR 123',(12,56),cv2.FONT_HERSHEY_SIMPLEX,1.3,(0,0,0),2,cv2.LINE_AA)
        self.engine(sample,use_det=False,use_cls=False,use_rec=True)
        if detection:
            self.engine(sample,use_det=True,use_cls=False,use_rec=True)

    def inspect_hud(self,image):
        return self._inspect_hud(image)

    def _inspect_hud(self, image):
        multi=getattr(self,'multi_scale_hud',False) and self.dynamic_hud
        if not multi:
            return self._inspect_canvas(normalize_capture_size(image,self.layout['size']),None)
        size=self.layout['size']; bw,bh=size; h,w=image.shape[:2]
        aspect_error=(w/h)/(bw/bh)-1.
        # Keep the existing fast path for the calibrated aspect ratio. For
        # other ratios evaluate both plausible anchors independently.
        modes=('height',) if abs(aspect_error)<=.01 else (('width','height') if aspect_error<0 else ('height','width'))
        attempts=[]
        for mode in modes:
            canvas=(width_canvas if mode=='width' else height_canvas)(image,size)
            left,top=source_bounds(image,size,mode)
            attempts.append(self._inspect_canvas(canvas,mode,left,top))
        if len(attempts)==1: return attempts[0]
        summary=[{'mode':mode,'count':len(hud[1]) if hud[1] is not None else None,
                  'active':hud[6],'offset_y':hud[7].get('hud_offset_y'),
                  'geometry':hud[7].get('geometry'),
                  'alignment':hud[7].get('alignment',{}).get('status'),
                  'scale_search':hud[7].get('scale_search',{}).get('status')} for mode,hud in zip(modes,attempts)]
        valid=[hud for hud in attempts if hud[1] is not None]
        # Explicit ambiguity in either model must not become an approval in the other.
        ambiguous=any(str(x.get(k) or '').startswith('ambiguous') for x in summary for k in ('alignment','scale_search'))
        conflict=ambiguous or (len(valid)>1 and not same_physical_hud(image,size,*valid))
        if conflict or not valid:
            hud=attempts[0]; diag={**hud[7],'hud_offset_y':None,'normalization_search':summary,
                                  'normalization_status':'ambiguous' if conflict else 'no_candidate'}
            return hud[0],None,[],[],None,None,None,diag
        chosen=valid[0]
        # Cross-aspect fallback requires a real, non-conflicting arrow.
        if chosen[4] is None or chosen[6] is None:
            diag={**chosen[7],'hud_offset_y':None,'normalization_search':summary,'normalization_status':'active_uncertain'}
            return chosen[0],None,[],[],None,None,None,diag
        chosen[7].update(normalization_search=summary,normalization_status='selected')
        return chosen

    def _inspect_canvas(self,image,mode,valid_left=0,valid_top=0):
        multi=mode is not None
        slots, diagnostics = infer_party_layout(image, self.layout, self.number_templates)
        if slots is None and self.dynamic_hud:
            def active_check(im, rows, expected=None):
                a=choose_active([arrow_score(crop(im,r['arrow']),self.template) for r in rows],self.layout['arrow_threshold'],self.layout['arrow_margin'])
                b=choose_dark_number([number_brightness(crop(im,r['number'])) for r in rows],self.layout.get('number_margin',30.),self.layout.get('number_other_min',225.))
                if expected is not None:
                    if a != expected or b != expected:return False
                    gray=cv2.cvtColor(im,cv2.COLOR_BGR2GRAY)
                    rect=rows[expected-1]['number']
                    return all(number_template_score(gray,rect,digit)<.85
                               for i,digit in enumerate(self.number_templates,1) if i!=expected)
                return a is not None and (b is None or a==b)
            aligned, info = find_alignment(image,self.layout,self.number_templates,slots_for_count,infer_party_layout,active_check,cache=self._geometry_cache if self.geometry_cache else None,mode=mode)
            if aligned is not None:
                slots, diagnostics, dy = aligned
                diagnostics.update(hud_offset_y=dy, alignment=info)
            else:
                diagnostics.update(hud_offset_y=None, alignment=info)
                if info.get('failed_check')=='active_indicator':
                    candidate_rows=shift_slots(slots_for_count(self.layout,info['candidate_count']),info['candidate_offset_y'])
                    aa=[arrow_score(crop(image,r['arrow']),self.template) for r in candidate_rows]
                    bb=[number_brightness(crop(image,r['number'])) for r in candidate_rows]
                    info['active_evidence']={'arrow_scores':aa,'number_brightness':bb,
                        'arrow_slot':choose_active(aa,self.layout['arrow_threshold'],self.layout['arrow_margin']),
                        'number_slot':choose_dark_number(bb,self.layout.get('number_margin',30.),self.layout.get('number_other_min',225.))}
                # Do not override an explicit legacy ambiguity with broader search.
                if multi and info.get('status')=='no_common_offset':
                    recovered, detail=find_geometry(image,self.layout,self.number_templates,slots_for_count,infer_party_layout,active_check,valid_left=valid_left,valid_top=valid_top,base_mode=mode,cache=self._geometry_cache if self.geometry_cache else None,deadline=self.engine.deadline)
                    diagnostics['scale_search']=detail
                    if recovered is not None:
                        image,slots,diagnostics,g=recovered
                        diagnostics.update(hud_offset_y=0,geometry=g,scale_search=detail)
        elif slots is not None:
            diagnostics['hud_offset_y']=0
        if multi: diagnostics.setdefault('geometry',{'mode':mode,'scale':1.0})
        if slots is not None and multi and diagnostics['geometry']['mode']!='scale' and not covered(slots,self.layout['size'],valid_left,valid_top):
            slots=None;diagnostics.update(hud_offset_y=None,coverage='outside_real_pixels')
        if slots is None:
            return image, None, [], [], None, None, None, diagnostics
        scores = [arrow_score(crop(image, slot['arrow']), self.template) for slot in slots]
        arrow_active = choose_active(scores, self.layout['arrow_threshold'], self.layout['arrow_margin'])
        numbers = [number_brightness(crop(image, slot['number'])) for slot in slots]
        number_active = choose_dark_number(numbers, self.layout.get('number_margin',30.), self.layout.get('number_other_min',225.))
        active = None if arrow_active and number_active and arrow_active != number_active else (arrow_active or number_active)
        # A single detected number does not alone prove the gameplay HUD.
        if len(slots)==1 and arrow_active!=1:
            slots=None
        return image, slots, scores, numbers, arrow_active, number_active, active, diagnostics
