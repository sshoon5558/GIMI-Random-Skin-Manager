"""Calibrate HUD coordinates from a verified frame, then read native RGB pixels."""
from contextlib import nullcontext
from dataclasses import dataclass
from time import monotonic, sleep

from app_paths import DEFAULT_CONFIG
from game_detector import game_identity

HUD_READ_WINDOW = .280
HUD_REQUEST_WINDOW = .300
RETRY_INTERVAL = .012
NUMBER_RECHECK_INTERVAL = .028
LAST_NUMBER_PROBE = .264
BASELINE_WINDOW = .040
MIN_FADE_START_CONTRAST_CHANGE = .07
NEAR_WHITE_MIN = 245
MIN_BRIGHTNESS_GAP = 28
TRANSITION_BRIGHTNESS_GAP = 24
BRIGHT_PLATE_MIN = 215
FAINT_DIGIT_MAX = .55
OPAQUE_DIGIT_MIN = .67
MIN_DIGIT_CONTRAST_GAP = .18


def window_stamp(meta):
    return game_identity(meta), tuple(meta.get('client_rect_screen', ()))


@dataclass(frozen=True)
class FieldInput:
    slot: int
    hwnd: int
    time: float
    after_other_input: bool = False


@dataclass(frozen=True)
class Plate:
    box: tuple
    points: tuple
    digit: object
    glyph: object


@dataclass(frozen=True)
class FieldReference:
    window: tuple
    size: tuple
    plates: tuple
    arrows: tuple
    arrow: object
    arrow_detail: object
    arrow_threshold: float
    arrow_margin: float
    color_mode: str | None


@dataclass(frozen=True)
class PlateTone:
    light: int
    exact: bool
    near_white: bool


@dataclass(frozen=True)
class GlyphProfile:
    rows: slice
    columns: slice
    left: int
    right: int
    weights: object
    pattern: object
    core: object
    contrast: float


def glyph_signal(gray, rows, columns, left, right, weights):
    band=gray[rows].astype('float32')
    background=band[:,[left]]*(1-weights)+band[:,[right]]*weights
    return background-band[:,columns]


def glyph_profile(digit):
    import numpy as np
    h,w=digit.shape
    rows=slice(round(.19*(h-1)),round(.81*(h-1))+1)
    columns=slice(round(.28*(w-1)),round(.72*(w-1))+1)
    if h<10 or columns.stop-columns.start<4:return None
    left,right=round(.16*(w-1)),round(.84*(w-1))
    weights=(np.arange(columns.start,columns.stop,dtype='float32')-left)/(right-left)
    pattern=glyph_signal(digit,rows,columns,left,right,weights)
    core=pattern>=max(52,float(pattern.max())*.55)
    if core.sum()<4:return None
    return GlyphProfile(rows,columns,left,right,weights,pattern,core,float(np.median(pattern[core])))


def digit_contrast(image,plate,origin,*,minimum=18):
    import cv2
    import numpy as np
    profile=plate.glyph
    if profile is None:return None
    gray=cv2.cvtColor(view(image,plate.box,origin),cv2.COLOR_BGR2GRAY)
    signal=glyph_signal(gray,profile.rows,profile.columns,profile.left,profile.right,profile.weights)
    contrast=float(np.median(signal[profile.core]))
    if contrast<minimum:return None
    fit=cv2.matchTemplate(signal,profile.pattern,cv2.TM_CCOEFF_NORMED)[0,0]
    return contrast/profile.contrast if fit>=.75 else None


def plate_tone(image, plate, origin):
    if len(plate.points)<4:return None
    levels=[]
    neutral=0
    ox,oy=origin
    for x,y in plate.points:
        b,g,r=image[y-oy,x-ox,:3]
        low=int(min(b,g,r))
        levels.append(low)
        if low>=NEAR_WHITE_MIN:neutral+=1
    levels.sort()
    return PlateTone(levels[len(levels)//2],levels[0]==255,neutral*4>=len(levels)*3)


def bright_to_dark(bright, dark):
    return (bright is not None and dark is not None and bright.near_white and not dark.near_white
            and bright.light-dark.light>=MIN_BRIGHTNESS_GAP)


def view(image, box, origin):
    x,y,w,h=box
    x-=origin[0]; y-=origin[1]
    if x<0 or y<0 or x+w>image.shape[1] or y+h>image.shape[0]:
        raise ValueError('HUD 번호판이 캡처 범위를 벗어났습니다.')
    return image[y:y+h,x:x+w]


def plate_match(gray, rect, digit):
    import cv2
    x,y,w,h=rect
    left=max(0,x-4);top=max(0,y-6)
    area=gray[top:y+h+6,left:x+w+4]
    dh,dw=digit.shape
    if area.shape[0]<dh or area.shape[1]<dw:return (-1.,0,0)
    _,score,_,(dx,dy)=cv2.minMaxLoc(cv2.matchTemplate(area,digit,cv2.TM_CCOEFF_NORMED))
    return score,left+dx,top+dy


def align_native_plate(image, box, origin, digit):
    """Correct rounding from the canonical HUD projection once during calibration."""
    import cv2
    x,y,w,h=box
    try:sample=view(image,(x-1,y-1,w+2,h+2),origin)
    except ValueError:return box
    gray=cv2.cvtColor(sample,cv2.COLOR_BGR2GRAY)
    _,score,_,(dx,dy)=cv2.minMaxLoc(cv2.matchTemplate(gray,digit,cv2.TM_CCOEFF_NORMED))
    return (x+dx-1,y+dy-1,w,h) if score>=.82 else box


def arrow_detail(gray,template_width):
    import cv2
    gray=gray.astype('float32')
    return gray-cv2.GaussianBlur(gray,(0,0),max(1.,template_width*.12))


def pad_box(box,size,left_margin,right_margin,y_margin):
    x,y,w,h=box
    left,top=max(0,x-left_margin),max(0,y-y_margin)
    right,bottom=min(size[0],x+w+right_margin),min(size[1],y+h+y_margin)
    return left,top,right-left,bottom-top


def calibrate_field(image,meta,hud,detector):
    """Use the same alignment that verified the names, without resampling RGB evidence."""
    import cv2
    from statistics import median
    from ocr_geometry import canvas_mapping

    canonical,rows,_,_,_,_,active,diagnostics=hud
    if not rows or active not in range(1,len(rows)+1):return None,'온필드 표시 미확인'
    if not {'client_size','roi_origin_client','client_rect_screen'} <= meta.keys():
        return None,'캡처 좌표 없음'
    size=tuple(meta['client_size'])
    ox,oy=meta['roi_origin_client']
    geometry=diagnostics.get('geometry',{})
    mode=geometry.get('base_mode',geometry.get('mode','height'))
    scale=geometry.get('scale',1.)
    tx,ty=geometry.get('tx',0.),geometry.get('ty',0.)
    sx,sy,dx,dy=canvas_mapping(image,detector.layout['size'],mode)

    def raw_box(x,y,w,h):
        return (ox+round((scale*x+tx-dx)/sx),oy+round((scale*y+ty-dy)/sy),
                max(1,round(scale*w/sx)),max(1,round(scale*h/sy)))

    gray=cv2.cvtColor(canonical,cv2.COLOR_BGR2GRAY)
    matches=[plate_match(gray,row['number'],digit) for row,digit in zip(rows,detector.number_templates)]
    inactive=[i for i in range(len(rows)) if i!=active-1]
    if any(matches[i][0]<.70 for i in inactive):return None,'비온필드 번호판 위치 미확인'
    offsets=[(matches[i][1]-rows[i]['number'][0],matches[i][2]-rows[i]['number'][1]) for i in inactive]
    shift=tuple(round(median(axis)) for axis in zip(*offsets)) if offsets else (0,0)
    plates=[]
    origin=(ox,oy)
    try:
        for i,(row,digit,match) in enumerate(zip(rows,detector.number_templates,matches)):
            score,x,y=match
            if i==active-1 and (score<.80 or abs(x-row['number'][0]-shift[0])>6 or abs(y-row['number'][1]-shift[1])>6):
                x,y=row['number'][:2]
                x+=shift[0];y+=shift[1]
            dh,dw=digit.shape
            box=raw_box(x,y,dw,dh)
            resized=cv2.resize(digit,box[2:])
            box=align_native_plate(image,box,origin,resized)
            rx,ry,rw,rh=box
            view(image,box,origin)
            # Inner side bands exclude antialiased edges and the centered glyph.
            local={(round((rw-1)*a),round((rh-1)*b))
                   for a in (.18,.82) for b in (.28,.5,.72)}
            points=tuple((rx+a,ry+b) for a,b in sorted(local) if resized[b,a]==255)
            # Store only the small expected number template.
            plates.append(Plate(box,points,resized,glyph_profile(resized)))
        tones=[plate_tone(image,plate,origin) for plate in plates]
        ah,aw=detector.template.shape[:2]
        arrow=cv2.resize(detector.template,(max(2,round(scale*aw/sx)),max(2,round(scale*ah/sy))))
        arrow=cv2.cvtColor(arrow,cv2.COLOR_BGR2GRAY)
        # The arrow can sit farther left of a wider custom portrait.
        arrows=tuple(pad_box(raw_box(*row['arrow']),size,plate.box[2]*2,
                             max(2,arrow.shape[1]//2),max(2,arrow.shape[0]//5))
                     for row,plate in zip(rows,plates))
    except ValueError:
        return None,'번호판이 캡처 영역 밖에 있음'
    current=tones[active-1]
    if inactive and all(bright_to_dark(tones[i],current) for i in inactive):
        color_mode='exact' if all(tones[i].exact for i in inactive) else 'near'
        reason=''
    else:
        color_mode=None
        reason='번호판 밝기 차이 미확인' if inactive else '비교할 비온필드 번호판 없음'
    reference=FieldReference(window_stamp(meta),size,tuple(plates),arrows,arrow,arrow_detail(arrow,arrow.shape[1]),
                             detector.layout['arrow_threshold'],detector.layout['arrow_margin'],color_mode)
    # The full HUD/identity check already verified the arrow when it agrees
    # with the active slot. Keep its coordinates even if the raw plate is pale.
    if reason and hud[4]!=active:
        observed=inspect_field(reference,image,origin)
        if observed is None or observed[0]!=active:return None,reason
    return reference,reason


def digit_matches(image, plate, origin):
    import cv2
    crop=cv2.cvtColor(view(image,plate.box,origin),cv2.COLOR_BGR2GRAY)
    if float(crop.std())<9:return False
    score=cv2.matchTemplate(crop,plate.digit,cv2.TM_CCOEFF_NORMED)[0,0]
    return score>=.65


def field_arrow_score(reference,image,box,origin):
    import cv2
    gray=cv2.cvtColor(view(image,box,origin),cv2.COLOR_BGR2GRAY)
    h,w=reference.arrow.shape
    if min(gray.shape[0]-h,gray.shape[1]-w)<0 or int(gray.max())-int(gray.min())<18:return -1.
    _,score,_,_=cv2.minMaxLoc(cv2.matchTemplate(gray,reference.arrow,cv2.TM_CCOEFF_NORMED))
    if score>=reference.arrow_threshold:return score
    strength=arrow_detail(gray,w)
    _,detail,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(strength,reference.arrow_detail,cv2.TM_CCOEFF_NORMED))
    if float(strength[y:y+h,x:x+w].std())>=4:return max(score,detail)
    return score


def inspect_field(reference,image,origin):
    """Return the visible slot and the HUD evidence that identified it."""
    plates=reference.plates
    tones=[plate_tone(image,plate,origin) for plate in plates]
    arrows=[field_arrow_score(reference,image,box,origin) for box in reference.arrows]
    strongest=sorted(range(len(arrows)),key=arrows.__getitem__,reverse=True)
    first=strongest[0]
    arrow=None
    if arrows[first]>=reference.arrow_threshold:
        if len(arrows)>1:
            second=arrows[strongest[1]]
            if second>=reference.arrow_threshold or arrows[first]-second<reference.arrow_margin:return None
        arrow=first

    number,source=number_slot(image,plates,tones,origin)
    if arrow is not None:
        if number is not None and number!=arrow:return None
        if all(digit_matches(image,plate,origin) for i,plate in enumerate(plates) if i!=arrow):
            target=plates[arrow]
            if digit_matches(image,target,origin):
                return arrow+1,'화살표' if source is None else source+'·화살표'
            if digit_contrast(image,target,origin,minimum=12) is not None:
                return arrow+1,'화살표·숫자 대비'
        return None
    if number is not None and (source=='숫자 대비' or all(digit_matches(image,plate,origin) for plate in plates)):
        return number+1,source
    return None


def number_slot(image,plates,tones,origin):
    dark=[i for i,tone in enumerate(tones) if tone is not None and not tone.near_white]
    if len(dark)==1 and len(plates)>1:
        candidate=dark[0]
        others=[tone for i,tone in enumerate(tones) if i!=candidate]
        if all(bright_to_dark(tone,tones[candidate]) for tone in others):
            return candidate,'번호판 정확 흰색' if all(tone.exact for tone in others) else '번호판 근접 흰색'
    if len(plates)>1 and all(tone and tone.light>=BRIGHT_PLATE_MIN for tone in tones):
        candidate=contrast_slot(image,plates,tones,origin)
        if candidate is not None:return candidate,'숫자 대비'
    return None,None


def contrast_slot(image,plates,tones,origin):
    contrasts=[digit_contrast(image,plate,origin) for plate in plates]
    faint=[i for i,contrast in enumerate(contrasts) if contrast is not None and contrast<=FAINT_DIGIT_MAX]
    if len(faint)!=1:return None
    candidate=faint[0]
    minimum=max(OPAQUE_DIGIT_MIN,contrasts[candidate]+MIN_DIGIT_CONTRAST_GAP)
    if all(tone.near_white and contrast is not None and contrast>=minimum
           for i,(tone,contrast) in enumerate(zip(tones,contrasts)) if i!=candidate):
        return candidate
    return None


def faded_number(opaque,faded,opaque_ink,faded_ink):
    if bright_to_dark(faded,opaque) or opaque_ink<.59 or faded_ink>FAINT_DIGIT_MAX:return False
    ink_gap=opaque_ink-faded_ink
    # The change is visible before the former on-field background is fully white.
    return ink_gap>=.19 or (ink_gap>=.125 and opaque.light-faded.light>=TRANSITION_BRIGHTNESS_GAP)


def pair_ink(image,plates,origin,former,target):
    return tuple(digit_contrast(image,plates[i],origin,minimum=12) for i in (former,target))


def read_pair_baseline(reference,image,origin,former,target):
    plates=reference.plates
    old,new=pair_ink(image,plates,origin,former,target)
    if old is None or new is None:return None
    former_tone=plate_tone(image,plates[former],origin)
    target_tone=plate_tone(image,plates[target],origin)
    if former_tone and target_tone and faded_number(target_tone,former_tone,new,old):
        return old,new
    return None


def inspect_number_switch(reference,image,origin,previous,requested,baseline=None):
    """Read the two changing plates first. Consult the other plates only to confirm or resolve ambiguity."""
    plates=reference.plates
    former,target=previous-1,requested-1
    tones=[plate_tone(image,plate,origin) for plate in plates]
    old,new=tones[former],tones[target]
    if former!=target and old is not None and new is not None:
        old_ink,new_ink=pair_ink(image,plates,origin,former,target)
        if old_ink is not None and new_ink is not None:
            candidate=None
            if faded_number(old,new,old_ink,new_ink):
                candidate=requested,'번호판 명암 전환'
            elif (baseline and old_ink-baseline[0]>=MIN_FADE_START_CONTRAST_CHANGE
                  and baseline[1]-new_ink>=MIN_FADE_START_CONTRAST_CHANGE):
                candidate=requested,'번호판 전환 시작 확인'
            elif faded_number(new,old,new_ink,old_ink):
                candidate=previous,'번호판 명암'
            if candidate and all(tone and tone.near_white and (digit_contrast(image,plate,origin) or 0.)>=.60
                                 for i,(plate,tone) in enumerate(zip(plates,tones)) if i not in (former,target)):
                return candidate
    slot,source=number_slot(image,plates,tones,origin)
    if slot is not None and (source=='숫자 대비' or all(digit_matches(image,plate,origin) for plate in plates)):
        return slot+1,source
    return None


def boxes_roi(boxes,size):
    w,h=size
    return (min(b[0] for b in boxes)/w,min(b[1] for b in boxes)/h,
            max(b[0]+b[2] for b in boxes)/w,max(b[1]+b[3] for b in boxes)/h)


def wait_for_number_probe(at,deadline,stale,clock,wait):
    while not stale():
        now=clock()
        if now>=deadline:return False
        if now>=at:return True
        wait(min(at-now,RETRY_INTERVAL))
    return False


def read_number_switch(reference,executables,previous,request,stale,*,
                       delay_ms=DEFAULT_CONFIG['hud_change_delay_ms'],capture=None,clock=monotonic,wait=sleep):
    """Check at the configured delay and keep the same request alive while the HUD is late."""
    from ocr_backend import reuse_party_capture
    requested=request.slot
    deadline=request.time+HUD_READ_WINDOW
    if not (1<=previous<=len(reference.plates) and 1<=requested<=len(reference.plates)):return None
    if stale() or clock()>=deadline:return None
    if previous==requested and len(reference.plates)==1:
        # A solo party has no other plate to compare with.
        return read_field(reference,executables,requested,deadline,stale,capture=capture,clock=clock,wait=wait)
    delay_needed=previous!=requested or request.after_other_input
    at=request.time+delay_ms/1000 if delay_needed else request.time
    last_probe=request.time+LAST_NUMBER_PROBE
    roi=boxes_roi([plate.box for plate in reference.plates],reference.size)

    def checked_capture(grab,region):
        image,meta=grab(region,executables)
        if window_stamp(meta)!=reference.window or tuple(meta['client_size'])!=reference.size:
            raise ValueError('게임 캡처 위치가 바뀌었습니다.')
        return image,meta

    try:
        with (reuse_party_capture() if capture is None else nullcontext(capture)) as grab:
            baseline=None
            if previous!=requested and clock()<min(at,request.time+BASELINE_WINDOW) and not stale():
                former,target=previous-1,requested-1
                pair_roi=boxes_roi([reference.plates[i].box for i in (former,target)],reference.size)
                image,meta=checked_capture(grab,pair_roi)
                if clock()<at:
                    baseline=read_pair_baseline(reference,image,meta['roi_origin_client'],former,target)
                del image
            alternate=None
            while wait_for_number_probe(at,deadline,stale,clock,wait):
                started=clock()
                image,meta=checked_capture(grab,roi)
                reading=inspect_number_switch(reference,image,meta['roi_origin_client'],previous,requested,baseline)
                del image
                if stale() or clock()>=deadline:return None
                if reading and reading[0]==requested:return (*reading,meta)
                stable=reading is not None and alternate is not None and alternate[0]==reading[0]
                alternate=(*reading,meta) if reading else None
                if started>=last_probe:return alternate if stable else None
                next_at=started+NUMBER_RECHECK_INTERVAL
                at=last_probe if next_at>=last_probe-RETRY_INTERVAL else next_at
    except (OSError,RuntimeError,ValueError):
        return None
    return None


def read_field(reference,executables,requested,deadline,stale,*,accept_other=False,
               capture=None,clock=monotonic,wait=sleep):
    from ocr_backend import reuse_party_capture
    if not 1<=requested<=len(reference.plates) or stale() or clock()>=deadline:return None
    roi=boxes_roi([plate.box for plate in reference.plates]+list(reference.arrows),reference.size)
    try:
        with (reuse_party_capture() if capture is None else nullcontext(capture)) as grab:
            return read_field_frames(reference,executables,requested,deadline,stale,accept_other,
                                     grab,clock,wait,roi)
    except (OSError,RuntimeError,ValueError):
        return None


def read_field_frames(reference,executables,requested,deadline,stale,accept_other,grab,clock,wait,roi):
    alternate=None
    agreeing=0
    while clock()<deadline and not stale():
        started=clock()
        image,meta=grab(roi,executables)
        if window_stamp(meta)!=reference.window or tuple(meta['client_size'])!=reference.size:return None
        reading=inspect_field(reference,image,meta['roi_origin_client'])
        if stale() or clock()>=deadline:return None
        if reading:
            slot,source=reading
            if slot==requested:return slot,source,meta
            if accept_other:
                agreeing=agreeing+1 if alternate and alternate[0]==slot else 1
                alternate=slot,source,meta
        else:
            alternate=None
            agreeing=0
        pause=started+RETRY_INTERVAL-clock()
        if clock()+max(0.,pause)>=deadline:break
        if pause>0:wait(pause)
    return alternate if agreeing>=2 and not stale() and clock()<deadline else None
