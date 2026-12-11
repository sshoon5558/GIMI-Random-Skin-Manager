"""Compact always-on-top Tk skin browser. UI actions never call OCR."""
import ctypes
import math
import os
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, messagebox, simpledialog
from overlay_controls import ranked_names
from overlay_scroll import AutoScroll, wheel_view, sync_region
from skin_database import original_name
from skin_scope import SCOPE_LABELS
from overlay_focus import (foreground_game, game_window, game_pointer_blocked, paint_overlay, popup_has_focus,
                           remember_popup_focus, restore_popup_focus, set_pointer_passthrough)
from overlay_ime import composed_query, composition_text
from overlay_catalog import ko_name, footer_character_name, metadata, skin_title, sort_characters, touch, collection_skin_order, carousel_skins, drag_target, window_geometry, reloaded_skin, party_arc_geometry, party_arc_extent, party_arc_pose, party_arc_steps, portrait_asset, portrait_index, TRAVELER_NAMES
from app_paths import (DEFAULT_CONFIG, RESOURCE_ROOT, TIMER_SCOPES, HUD_CHANGE_DELAY_MIN_MS,
                       HUD_CHANGE_DELAY_MAX_MS, HUD_CHANGE_DELAY_STEP_MS, hud_change_delay_ms,
                       parse_hud_change_delay, timer_minimum, user_file)
from fast_switch import PACK_PREVIEW_FILE, is_pack_name, known_pack, pack_member_names, pack_names, selected_variant
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk
from PIL import Image, ImageChops, ImageOps, ImageTk, ImageDraw, ImageColor
from overlay_model import PreviewStore, current_skin, crop_box
from preview_files import find_preview, preview_stamp
from traveler_identity import TRAVELER_LABELS
from safe_fs import checked_path
from overlay_canvas import OverlayCanvas
from window_motion import WindowClip, eased_geometry, next_frame_delay
from window_surface import LiveStageSwap, WindowSurface, StageImage
from status_bitmap import (BufferedStatus, status_image, TOAST_TITLE_FONT, TOAST_BODY_FONT,
                           TOAST_PADDING_X, TOAST_TITLE_PADDING_Y, TOAST_BODY_PADDING_Y, TOAST_WRAP)

THEMES={
 'dark':dict(bg='#141820', panel='#28313c', tile='#35404d', text='#edf0f6',muted='#9ca8b9',accent='#94c7ff',selected='#f3f6ff',star='#edbd62',ban='#f18d8d'),
 'light':dict(bg='#cbd4df',panel='#f4f7fb',tile='#e3e8ef',text='#202a38',muted='#66758a',accent='#245da8',selected='#ffffff',star='#a16d00',ban='#bc4040')}

TITLE_BAR_PADDING = 3
CARD_DOUBLE_CLICK_MS = 220
CARD_REPEAT_TAG = 'RSMPartyCardRepeat'
MOTION_RATES = (0, 30, 60, 90, 120)
FADE_DURATION = .54
DISPLAY_MODE_ICONS = {'pin': '📌', 'fade': '🍂', 'hide': '💤'}
EMPTY_COLLECTION_ENTRY = {'known_skins': (), 'excluded_skins': ()}
OUTGOING_PAGE = 'RSMOutgoingPage'
ICON_DECODE_LIMIT = 24_000_000


class PreviewCache:
    """Bound the cached RGBA pixel budget separately from the visible tiles."""
    def __init__(self,budget=24*1024**2):
        self.budget=budget
        self.items=OrderedDict()
        self.bytes=0

    def get(self,key):
        item=self.items.get(key)
        if item is None:return None
        self.items.move_to_end(key)
        return item[0]

    def put(self,key,photo):
        weight=photo.width()*photo.height()*4
        if weight>self.budget:return
        old=self.items.pop(key,None)
        if old is not None:self.bytes-=old[1]
        self.items[key]=(photo,weight)
        self.bytes+=weight
        while self.bytes>self.budget or len(self.items)>512:
            _,(_,evicted)=self.items.popitem(last=False)
            self.bytes-=evicted

    def clear(self):
        self.items.clear()
        self.bytes=0

class Clicks:
    def __init__(self,root):
        self.root=root; self.timer=None; self.key=None
        try:self.delay=int(ctypes.windll.user32.GetDoubleClickTime())+30
        except Exception:self.delay=530
    def cancel(self):
        if self.timer is not None:self.root.after_cancel(self.timer)
        self.timer=None;self.key=None
    def single(self,key,fn):
        if self.timer is not None:
            if self.key==key:return 'break'
            self.cancel()
        self.key=key
        def run():
            self.timer=None;self.key=None;fn(False)
        self.timer=self.root.after(self.delay,run);return 'break'
    def double(self,key,fn):
        self.cancel();fn(True);return 'break'
    def bind(self,widget,key,fn,previous=None):
        for item in [widget,*widget.winfo_children()]:
            item.bind('<Button-1>',lambda e:self.single((key,1),fn))
            item.bind('<Double-Button-1>',lambda e:self.double((key,1),fn))
            if previous:
                item.bind('<Button-3>',lambda e:self.single((key,3),previous))
                item.bind('<Double-Button-3>',lambda e:self.double((key,3),previous))

class ActionClicks:
    """First click commits once; second click only reloads a successful first click."""
    def __init__(self):self.last=None;self.at=0.
    def cancel(self):self.last=None;self.at=0.
    def single(self,key,fn):
        self.last=None
        if fn():self.last=key;self.at=time.monotonic()
        return 'break'
    def double(self,key,reload):
        if self.last==key and time.monotonic()-self.at<=self.timeout():self.last=None;reload()
        else:self.last=None
        return 'break'
    @staticmethod
    def timeout():
        try:return ctypes.windll.user32.GetDoubleClickTime()/1000+.03
        except Exception:return .53
    @staticmethod
    def tolerance():
        try:return max(4,ctypes.windll.user32.GetSystemMetrics(36)//2),max(4,ctypes.windll.user32.GetSystemMetrics(37)//2)
        except Exception:return 5,5
    def icon_repeat(self,cid,x,y):
        if not isinstance(self.last,tuple) or len(self.last)!=4 or self.last[0]!='icon':return False
        _,old,ox,oy=self.last;tx,ty=self.tolerance()
        return old==cid and abs(x-ox)<=tx and abs(y-oy)<=ty and time.monotonic()-self.at<=self.timeout()
    def bind(self,widget,key,fn,reload,show_applied=None):
        for item in [widget,*widget.winfo_children()]:
            item.bind('<Button-1>',lambda e:self.single((key,1),fn))
            item.bind('<Double-Button-1>',lambda e:self.double((key,1),reload))
            if show_applied:
                item.bind('<Button-3>',lambda e:show_applied())

class Overlay:
    def __init__(self,app):
        self.app=app; self.model=app.overlay_model;self.root=app.root
        self.win=self.make_main_window()
        self.stage=0;self.theme=getattr(app,'config',{}).get('overlay_theme','dark');self.theme=self.theme if self.theme in THEMES else 'dark';self.store=PreviewStore(user_file('overlay_previews.json'));self.clicks=Clicks(self.root);self.action_clicks=ActionClicks()
        self.search=tk.StringVar();self.message=tk.StringVar(value='F9 온필드 · F11 파티')
        self.cache=PreviewCache();self.icon_sources={};self.arc_release=None;self.pending_icon_skin=None;self.party_decoder=None;self.preview_paths=OrderedDict();self.skin_snapshot={};self.draw_epoch=0;self.layout_signature=None;self.scroll_key=None;self.scroll_value=0.;self.grid_canvas=None;self.portraits={};self.portrait_index=None;self.editor=None;self.drag=None
        self.party_pack_previews={}
        self.icon_entry_sources=OrderedDict()
        self.icon_entry_jobs={}
        self.icon_entry_poll=None
        self.icon_entry_action=None
        self.scale=1.;self.game_meta=None;self.rect=None;self.fade_job=None;self.capture_hidden=False;self.popup=None;self.sort_mode='ko_asc';self.alias_view=set();self.icon_mode=False;self.party_view_return=None;self.motion=None;self.drag_offset=0.;self.party_positions={};self.alpha=max(.35,min(1.,float(getattr(app,'config',{}).get('overlay_alpha',.94))));self.win.attributes('-alpha',self.alpha)
        self.display_mode=getattr(app,'config',{}).get('overlay_display_mode','hide');self.display_mode=self.display_mode if self.display_mode in ('pin','fade','hide') else 'hide'
        self.fade_seconds=max(1,min(120,int(getattr(app,'config',{}).get('overlay_fade_seconds',5))));self.body_hidden=False;self.aux_hidden=[];self.modal=False;self.anchor=None;self.bar_drag=None;self.icon_zoom=False;self.row_motion=0;self.search_job=None
        self.search_entry=None;self.ime_job=None;self.last_query=None
        self.wheel_job=None;self.wheel_request=None
        self.list_skin_motion=None;self.applied_preview=None
        self.fade_deadline=None
        self.hotkey_hidden=self.hotkey_closing=False
        self.wheel_visible_since=None
        self.party_focus_request=None
        self.body_host=None;self.layout_preparing=False
        self.resize_job=None;self.resize_target=None;self.outgoing_page=None;self.window_clip=None
        self.window_clip_extent=None
        self.pending_page=None
        self.stage_surface=None;self.stage_next_surface=None;self.stage_image=None;self.stage_geometry=None
        self.stage_alpha=self.alpha
        self.hidden_stage=None
        self.theme_cover=None
        self.live_alpha_held=False
        self.window_color_key=None
        self.live_swap=None
        self.transition_focus=None
        self.party_collection_enabled=False
        self.card_drag=None
        self.card_click=None
        self.card_feedback_job=None
        self.party_hover_job=None
        self.party_row_click=None
        self.party_emphasis_job=None
        self.travel_job=None;self.visual_position=None
        self.motion_fps=getattr(app,'config',{}).get('overlay_motion_fps',0)
        if self.motion_fps not in MOTION_RATES:self.motion_fps=0
        self.window_animation=getattr(app,'config',{}).get(
            'overlay_window_animation',DEFAULT_CONFIG['overlay_window_animation']) is True
        self.last_visible_stage=0
        self.pointer_blocked=False
        self.sync_window=None;self.sync_tooltip=None;self.sync_dismiss_job=None
        self.capture_status_windows=[]
        self.sync_capture_bounds=None;self.sync_detail=''
        for event in ('<ButtonPress>','<ButtonRelease>','<MouseWheel>','<Motion>','<Enter>','<KeyPress>'):
            self.root.bind_class(OUTGOING_PAGE,event,lambda _: 'break')
        for event in ('<ButtonPress-1>','<ButtonPress-3>'):
            self.root.bind_class('RSMOutsideSettings',event,self.outside_settings)
        self.root.bind_class(CARD_REPEAT_TAG,'<ButtonPress-1>',self.card_repeat_press)
        self.root.bind_class(CARD_REPEAT_TAG,'<ButtonRelease-1>',self.card_repeat_release)
        self.root.bind_class(CARD_REPEAT_TAG,'<Enter>',self.party_card_enter)
        self.all_menu=None;self.all_menu_anchor=None;self.all_button=None;self.party_form_button=None;self.debug_buttons={};self.toast=None;self.toast_job=None;self.toast_layout_job=None;self.fit_job=None;self.page_body=None;self.toast_pending=None;self.transparent_key='#ff00ff';self.party_bg=self.c['bg'];self.update_geometry();self.render();self.arm_fade();self.root.after(500,self.geometry_tick);self.root.bind_all('<Motion>',self.pointer_activity,add="+");self.root.bind_all('<KeyPress>',self.key_activity,add="+");self.root.bind_all('<ButtonPress-1>',self.outside_settings,add="+");self.root.bind_all('<ButtonPress-3>',self.outside_settings,add="+");self.root.after(40,self.hover_tick)

    def make_main_window(self,*,withdraw=False):
        window=tk.Toplevel(self.root)
        if withdraw:window.withdraw()
        window.title('GIMI · Skins')
        window.overrideredirect(True)
        window.attributes('-topmost',True)
        window.bind('<Destroy>',self.release_stage_surface,add='+')
        window.bind('<FocusOut>',lambda _:self.root.after_idle(self.sync_pointer),add='+')
        return window
    @property
    def c(self):return THEMES[self.theme]
    def px(self,x):return max(1,round(x*self.scale))
    def motion_delay(self,legacy=15):
        return round(1000/self.motion_fps) if self.motion_fps else legacy
    def font(self,size=11,family='Segoe UI',*style):
        # Negative Tk sizes are pixels, not points: avoid DPI × game scale twice.
        return (family,-max(8,self.px(size)),*style)
    def label(self,parent,text='',**kw):
        defaults=dict(bg=self.c['panel'],fg=self.c['text'],font=self.font(),bd=0);defaults.update(kw)
        if 'font' in kw:defaults['font']=self.font(kw['font'][1],kw['font'][0],*kw['font'][2:])
        return tk.Label(parent,text=text,**defaults)
    def button(self,parent,text,fn,**kw):
        defaults=dict(bg=self.c['tile'],fg=self.c['text'],activebackground=self.c['accent'],activeforeground=self.c['bg'],relief='flat',bd=0,highlightthickness=0,takefocus=False,padx=self.px(6),pady=self.px(3),font=self.font(),cursor='hand2');defaults.update(kw)
        if 'font' in kw:defaults['font']=self.font(kw['font'][1],kw['font'][0],*kw['font'][2:])
        return tk.Button(parent,text=text,command=fn,**defaults)
    def effective_alpha(self):
        return self.alpha
    def status(self,msg,*,open_status=True):
        self.message.set(msg)
        if self.hotkey_hidden or (not open_status and (self.stage<0 or self.body_hidden)):
            return
        if self.capture_hidden:
            self.toast_pending=msg
            return
        if self.stage<0:
            if self.party_view_return is not None:self.restore_party_view()
            self.stage=0;self.render()
        if self.stage==0:
            self.wake_body();self.fit_window();self.show_window();self.set_alpha(self.effective_alpha());self.arm_fade()
        else:self.show_toast(msg)
    def show_window(self,window=None,*,keep_no_activate=False):
        w=window or self.win
        if w.state()!='withdrawn':return
        # Non-activating status/restore: never deliberately steal game focus.
        gui=None;hwnd=None;style=None
        try:
            import win32gui as gui
            hwnd=gui.GetParent(w.winfo_id()) or w.winfo_id();style=gui.GetWindowLong(hwnd,-20);gui.SetWindowLong(hwnd,-20,style|0x08000000)
        except Exception:gui=None
        try:w.deiconify();w.update_idletasks()
        finally:
            if gui is not None and hwnd and style is not None and not keep_no_activate:
                try:gui.SetWindowLong(hwnd,-20,style)
                except Exception:pass
        if w is self.win and self.pointer_blocked:set_pointer_passthrough(w,True)
        if w is self.win:self.mark_window_open()
    def field_notice(self,message):
        self.message.set(message)
        if self.stage>=1 and not self.body_hidden:self.show_toast(message)
    def dismiss_toast(self):
        if self.toast_layout_job is not None:self.root.after_cancel(self.toast_layout_job);self.toast_layout_job=None
        if self.toast_job is not None:
            try:self.root.after_cancel(self.toast_job)
            except tk.TclError:pass
        self.toast_job=None
        if self.toast is not None:
            self.toast.destroy();self.toast=None
    def position_toast(self):
        if self.toast is None:return
        w=self.toast;w.update_idletasks();tw=w.winfo_reqwidth();th=w.winfo_reqheight();l,t,r,b=self.rect
        width,height,left,top=self.stage_geometry or self.win._rsm_geometry
        edge=left+width
        x=edge+self.px(7);y=top
        if x+tw>r:x=max(l,left-tw-self.px(7))
        if x<l or x+tw>r or (x<edge and x+tw>left):
            x=max(l,min(r-tw,edge-tw));y=top+height+self.px(7)
        self.place_window(w,tw,th,x,max(t,min(b-th,y)))
    def show_toast(self,msg):
        if self.capture_hidden or self.hotkey_hidden or self.stage<1:return
        if self.toast_job is not None:self.root.after_cancel(self.toast_job);self.toast_job=None
        w=self.toast
        if w is None or not w.winfo_exists():
            w=tk.Toplevel(self.root);w.withdraw();self.toast=w;w.overrideredirect(True);w.attributes('-topmost',True);w.configure(bg=self.c['panel'])
            self.label(w,'알림',bg=self.c['bg'],font=TOAST_TITLE_FONT,anchor='w',
                       padx=self.px(TOAST_PADDING_X),pady=self.px(TOAST_TITLE_PADDING_Y)).pack(fill='x')
            self.toast_label=self.label(w,msg,anchor='w',justify='left',wraplength=self.px(TOAST_WRAP),
                                       padx=self.px(TOAST_PADDING_X),pady=self.px(TOAST_BODY_PADDING_Y),
                                       font=TOAST_BODY_FONT)
            self.toast_label.pack(fill='both')
        else:self.toast_label.configure(text=msg)
        w.attributes('-alpha',self.alpha)
        if self.toast_layout_job is not None:self.root.after_cancel(self.toast_layout_job)
        def layout():
            self.toast_layout_job=None
            if self.toast is w:self.position_toast();self.show_window(w)
        self.toast_layout_job=self.root.after_idle(layout)
        def fade(i=0):
            if self.toast is not w:return
            if i>=10:self.dismiss_toast();return
            w.attributes('-alpha',self.alpha*(1-i/10));self.toast_job=self.root.after(45,lambda:fade(i+1))
        self.toast_job=self.root.after(4000,fade)
    def cancel_fade(self):
        if self.fade_job is not None:
            try:self.win.after_cancel(self.fade_job)
            except tk.TclError:pass
        self.fade_job=None
        self.fade_deadline=None

    def make_party_sync_window(self,*,detail=False):
        window=tk.Toplevel(self.root)
        window.withdraw()
        window.overrideredirect(True)
        window.attributes('-topmost',True)
        window.configure(bg=self.c['panel'])
        try:
            window.buffered_status=BufferedStatus.attach(window,self.show_window,
                None if detail else self.party_sync_hover,self.app.cancel_party_sync)
        except (OSError,tk.TclError):
            window.withdraw()
            window.buffered_status=None
        if window.buffered_status is None:self.build_party_sync_widgets(window,detail)
        return window

    def build_party_sync_widgets(self,window,detail):
        if detail:
            self.sync_detail_label=self.label(window,'',justify='left',anchor='w',
                wraplength=self.px(229),padx=self.px(9),pady=self.px(6))
            self.sync_detail_label.pack(fill='both',expand=True)
            return
        header=tk.Frame(window,bg=self.c['bg'])
        header.pack(fill='x')
        self.sync_controls=None
        self.sync_heading=self.label(header,'',bg=self.c['bg'],anchor='w',
            padx=self.px(7),font=('Segoe UI',10,'bold'))
        self.sync_heading.pack(side='left',fill='x',expand=True)
        self.sync_heading_default_padding=self.sync_heading.cget('pady')
        self.sync_cancel=self.button(header,'취소',self.app.cancel_party_sync)
        self.sync_detail_button=self.button(header,'상세',self.show_party_sync_detail)
        self.sync_detail_button.bind('<Enter>',lambda _:self.party_sync_hover(True))
        self.sync_detail_button.bind('<Leave>',lambda _:self.party_sync_hover(False))
        self.sync_hint=self.label(window,'',anchor='w',justify='left',
            wraplength=self.px(229),padx=self.px(9),pady=self.px(6))
        self.sync_hint.pack(fill='x')

    def toast_linespaces(self):
        fonts=tuple(self.font(size,family,*style) for family,size,*style in (TOAST_TITLE_FONT,TOAST_BODY_FONT))
        cached=getattr(self,'toast_font_metrics',None)
        if cached is None or cached[0]!=fonts:
            lines=tuple(tkfont.Font(root=self.root,font=font).metrics('linespace') for font in fonts)
            self.toast_font_metrics=(fonts,lines)
        return self.toast_font_metrics[1]

    def configure_party_sync_window(self,window,message,hint,controls=False,active=False,*,detail=False):
        window.status_content=(message,hint,controls,active)
        match_toast=controls and not detail
        if window.buffered_status is not None:
            left,top,right,bottom=self.rect
            window.buffered_status.image,window.buffered_status.buttons=status_image(
                self.px,self.c,message,hint,controls=controls,active=active,
                limit=(max(1,right-left),max(1,bottom-top)),
                toast_linespaces=self.toast_linespaces() if match_toast else None)
        elif detail:
            self.sync_detail_label.configure(text=hint)
        else:
            self.sync_heading.configure(text=message)
            self.sync_hint.configure(text=hint)
            self.sync_cancel.configure(state='normal' if active else 'disabled')
            if controls != self.sync_controls:
                self.sync_controls=controls
                self.sync_heading.configure(padx=self.px(TOAST_PADDING_X if match_toast else 7),
                    pady=self.px(TOAST_TITLE_PADDING_Y) if match_toast else self.sync_heading_default_padding)
                self.sync_hint.configure(pady=self.px(TOAST_BODY_PADDING_Y if match_toast else 6),
                                         wraplength=self.px(TOAST_WRAP if match_toast else 229))
                for button in (self.sync_cancel,self.sync_detail_button):
                    if controls:
                        button.configure(pady=0)
                        button.pack(side='right',padx=self.px(2),pady=self.px(3))
                    else:button.pack_forget()

    def place_party_sync_window(self,window,*,detail=False):
        left,top,right,bottom=self.rect
        buffered=window.buffered_status
        if buffered is not None:
            width,height=buffered.image.size
        else:
            # Use the pending widget requests before triggering a native paint.
            label=self.sync_detail_label if detail else self.sync_hint
            width,height=label.winfo_reqwidth(),label.winfo_reqheight()
            if not detail:
                heading=self.sync_heading
                header_width,header_height=heading.winfo_reqwidth(),heading.winfo_reqheight()
                if self.sync_controls:
                    for button in (self.sync_cancel,self.sync_detail_button):
                        header_width+=button.winfo_reqwidth()+2*self.px(2)
                        header_height=max(header_height,button.winfo_reqheight()+2*self.px(3))
                width=max(width,header_width)
                height+=header_height
        width=max(1,min(width,right-left))
        height=max(1,min(height,bottom-top))
        x=min(left+self.px(8),right-width)
        y=top+self.px(46)
        header_geometry=getattr(self.sync_window,'_rsm_geometry',None)
        if detail and header_geometry is not None:
            _,header_height,_,header_y=header_geometry
            y=header_y+header_height+self.px(3)
        y=max(top,min(bottom-height,y))
        was_visible=window.winfo_viewable()
        bounds=self.sync_capture_bounds
        if bounds and x<bounds[2] and x+width>bounds[0] and y<bounds[3] and y+height>bounds[1]:
            if was_visible:window.withdraw()
            return was_visible
        geometry=(width,height,x,y)
        if buffered is not None:
            try:
                buffered.present(geometry,self.show_window)
                return False
            except OSError:
                buffered.detach()
                window.buffered_status=None
                self.build_party_sync_widgets(window,detail)
                self.configure_party_sync_window(window,*window.status_content,detail=detail)
                return self.place_party_sync_window(window,detail=detail)
        changed=getattr(window,'_rsm_geometry',None)!=geometry
        self.place_window(window,*geometry)
        self.show_window(window,keep_no_activate=True)
        if changed and was_visible:
            window.update_idletasks()
            paint_overlay(window)
        return False

    def party_sync_hover(self,pointed):
        if pointed:self.show_party_sync_detail()
        else:self.dismiss_party_sync_detail()

    def dismiss_party_sync_detail(self):
        if self.sync_tooltip is not None:
            self.sync_tooltip.destroy()
            self.sync_tooltip=None

    def show_party_sync_detail(self):
        if self.sync_tooltip is not None:return
        self.sync_tooltip=self.make_party_sync_window(detail=True)
        window=self.sync_tooltip
        self.configure_party_sync_window(window,None,self.sync_detail,detail=True)
        self.place_party_sync_window(window,detail=True)

    def dismiss_party_sync(self):
        self.sync_dismiss_job=None
        self.dismiss_party_sync_detail()
        if self.sync_window is not None:
            self.sync_window.destroy()
            self.sync_window=None

    def party_sync_status(self,message,hint,detail,active,*,controls=True):
        if self.sync_dismiss_job is not None:
            self.root.after_cancel(self.sync_dismiss_job)
            self.sync_dismiss_job=None
        self.sync_detail=detail
        if self.sync_window is None:self.sync_window=self.make_party_sync_window()
        self.configure_party_sync_window(self.sync_window,message,hint,controls,active)
        self.place_party_sync_window(self.sync_window)
        if self.sync_tooltip is not None:
            self.configure_party_sync_window(self.sync_tooltip,None,detail,detail=True)
            self.place_party_sync_window(self.sync_tooltip,detail=True)
        if not active:self.sync_dismiss_job=self.root.after(6500,self.dismiss_party_sync)

    def skin_modifier_status(self,message,hint):
        self.party_sync_status(message,hint,'',True,controls=False)

    def capture_overlaps(self,window):
        if window is None or not window.winfo_viewable():return False
        width,height,x,y=self.stage_geometry if window is self.win and self.stage_geometry is not None else (
            window.winfo_width(),window.winfo_height(),window.winfo_rootx(),window.winfo_rooty())
        left,top,right,bottom=self.sync_capture_bounds
        return x<right and x+width>left and y<bottom and y+height>top

    def begin_status_capture(self,meta,roi,*,quiet=False):
        l,t,r,b=meta['client_rect_screen']
        x,y,u,v=roi
        self.sync_capture_bounds=(l+(r-l)*x,t+(b-t)*y,l+(r-l)*u,t+(b-t)*v)
        self.capture_status_windows=[]
        for window,detail in ((self.sync_window,False),(self.sync_tooltip,True)):
            if window is not None and (not quiet or self.capture_overlaps(window)):
                if self.place_party_sync_window(window,detail=detail):
                    self.capture_status_windows.append(window)
        delay=0.
        # A quiet timer should only touch windows that can interfere with capture.
        if not quiet or self.capture_overlaps(self.win) or self.capture_overlaps(self.toast):
            delay=self.hide_capture(meta,roi,quiet=quiet)
        if self.capture_status_windows:
            self.root.update_idletasks()
            try:
                if ctypes.windll.dwmapi.DwmFlush()==0:return delay
            except (AttributeError,OSError):
                pass
            return max(delay,.10)
        return delay

    def end_status_capture(self,*,quiet=False):
        self.sync_capture_bounds=None
        restore=self.capture_status_windows
        self.capture_status_windows=[]
        if self.capture_hidden:self.show_capture(quiet=quiet)
        for window,detail in ((self.sync_window,False),(self.sync_tooltip,True)):
            if window is not None and (not quiet or window in restore):
                self.place_party_sync_window(window,detail=detail)
    def pointer_inside(self):
        try:
            x,y=self.win.winfo_pointerxy()
            for w in (self.win,self.popup,self.editor,self.all_menu):
                if w is None or not w.winfo_exists() or not w.winfo_viewable():continue
                if w is self.win and self.stage_geometry is not None:
                    width,height,l,t=self.stage_geometry
                else:width,height,l,t=w.winfo_width(),w.winfo_height(),w.winfo_rootx(),w.winfo_rooty()
                if l<=x<l+width and t<=y<t+height:return True
        except tk.TclError:pass
        return False
    def sync_pointer(self):
        blocked=game_pointer_blocked(self.game_meta)
        if self.pointer_blocked!=blocked:
            self.pointer_blocked=blocked
            set_pointer_passthrough(self.win,blocked)
            if blocked:self.close_all_menu()
        return not blocked

    def hold_on_hover(self,*,pointer_ready=None):
        return (self.display_mode in ('fade','hide') and self.stage in (1,2)
                and not self.capture_hidden and not self.hotkey_closing
                and (self.sync_pointer() if pointer_ready is None else pointer_ready)
                and self.pointer_inside())
    def hover_tick(self):
        try:
            pointer_ready=self.sync_pointer()
            self.poll_all_menu()
            inside=self.hold_on_hover(pointer_ready=pointer_ready)
            if inside:
                if self.body_hidden or not getattr(self,'hover_held',False) or (
                        not self.live_alpha_held and getattr(self,'last_alpha',None)!=self.effective_alpha()):self.activity()
                self.cancel_fade()
            elif getattr(self,'hover_held',False) and not self.body_hidden:self.arm_fade()
            self.hover_held=inside
        finally:self.root.after(40,self.hover_tick)
    def set_alpha(self,value):
        if self.live_alpha_held:value=0.
        if getattr(self,'last_alpha',None)!=value:
            self.win.attributes('-alpha',value);self.last_alpha=value

    def hold_live_alpha(self,held):
        self.live_alpha_held=held
        opacity=self.effective_alpha()
        if self.body_hidden:
            opacity=min(.45,self.alpha) if self.display_mode=='hide' and not self.hotkey_closing else 0.
        self.set_alpha(opacity)
    def activity(self):
        if self.capture_hidden or self.hotkey_closing or self.stage<0:return
        self.wake_body();self.set_alpha(self.effective_alpha());self.arm_fade()
    def pointer_activity(self,event):
        if self.capture_hidden or self.hotkey_closing or self.stage<0 or not self.sync_pointer():return
        try:
            top=event.widget.winfo_toplevel()
            if top in (self.win,self.popup,self.editor) or str(event.widget).startswith(str(self.win)+'.'):
                if self.display_mode in ('fade','hide') and self.stage in (1,2):
                    self.hover_held=True;self.wake_body();self.set_alpha(self.effective_alpha());self.cancel_fade()
                else:self.activity()
        except (AttributeError,tk.TclError):pass
    def key_activity(self,event):
        if self.stage<0 or self.capture_hidden:return
        try:top=event.widget.winfo_toplevel()
        except AttributeError:return
        if top not in (self.win,self.popup,self.editor):return
        self.activity()
        if top!=self.win or isinstance(event.widget,(tk.Entry,ttk.Entry,tk.Text,tk.Spinbox)) or self.app.busy:return
        if event.keysym in ('Left','Right','Up','Down') and not event.state&0x0d:
            self.arrow(event.keysym.lower());return 'break'

    def navigation_key_focus(self):
        focused=self.win.focus_get()
        return (focused is not None and focused.winfo_toplevel() is self.win
                and not isinstance(focused,(tk.Entry,ttk.Entry,tk.Text,tk.Spinbox)))

    def focus_for_mouse(self):
        if self.capture_hidden:return
        if self.hotkey_closing:self.reopen()
        self.hotkey_hidden=False
        if self.stage==0 or (self.stage<0 and self.last_visible_stage==0):
            try:
                from win32gui import GetForegroundWindow
            except ImportError:
                def GetForegroundWindow():return None
            origin=GetForegroundWindow()

            def focus_party():
                if GetForegroundWindow()==origin or popup_has_focus(self.win):
                    self.take_mouse_focus()

            self.party_focus_request=focus_party
            self.stage=0
            self.body_hidden=False
            self.step(1)
            self.mark_window_open()
            return
        already_mapped=self.win.winfo_viewable()
        if already_mapped:self.take_mouse_focus()
        self.reopen()
        if not already_mapped:self.take_mouse_focus()

    def take_mouse_focus(self):
        # A deliberate hotkey can focus the popup even if the game's centered cursor was blocked.
        self.pointer_blocked=False
        set_pointer_passthrough(self.win,False)
        self.win.focus_force()

    def window_input_ready(self):
        return (self.stage in (1,2) and not self.body_hidden and not self.capture_hidden
                and self.page_body is not None and not self.page_changed(self.page_body)
                and self.pending_page is None
                and not self.layout_preparing and self.resize_job is None and self.window_clip is None
                and self.stage_surface is None and self.live_swap is None and self.theme_cover is None
                and self.win.winfo_viewable())

    def mark_window_open(self):
        if not self.window_input_ready():return
        if self.wheel_visible_since is None:
            self.wheel_visible_since=time.monotonic()
            if self.stage==1 and (self.party_collection_enabled or self.icon_mode) and not self.app.busy:
                party=bool(self.party_collection_enabled and self.party_view_ids())
                self.prepare_icon_entry(party,self.model.selected,self.search.get())
        focus=self.party_focus_request
        self.party_focus_request=None
        if focus is not None and self.stage==1:focus()

    def wheel_window_ready(self,stage,received_at=None):
        return (self.stage==stage and self.window_input_ready() and self.wheel_visible_since is not None
                and (received_at is None or received_at>=self.wheel_visible_since)
                and (self.fade_deadline is None or time.monotonic()<self.fade_deadline))

    def routed_wheel_ready(self,received_at=None):
        if not self.wheel_window_ready(self.stage,received_at):return False
        pack_turning=self.stage==1 and getattr(self.app,'party_pack_wheel_cid',None)==self.model.selected
        if not pack_turning and not self.app.overlay_allowed():return False
        if self.stage==1:return self.all_menu is None and self.model.selected in self.party_cards
        return not self.icon_drag and self.model.selected in self.filtered

    def wheel_route(self):
        if not self.routed_wheel_ready():return None
        try:
            import win32gui as gui
        except ImportError:
            return None
        child=self.win.winfo_id()
        window=gui.GetParent(child) or child
        foreground=gui.GetForegroundWindow()
        if foreground!=window:
            recent=getattr(self.app,'last_game',None)
            if recent is None or recent.get('hwnd')!=foreground:
                recent=foreground_game(self.app.config['game_executables'])
                if recent is None or recent['hwnd']!=foreground:return None
                self.app.last_game=recent
            return window,(),foreground
        if self.stage!=1:return None  # A focused Collection handles wheel events in Tk.
        canvas=self.party_canvas
        x,y=canvas.winfo_rootx(),canvas.winfo_rooty()
        end_x,end_y=x+canvas.winfo_width(),y+canvas.winfo_height()
        cards=[]
        for card,*_ in self.party_cards.values():
            left,top=card.winfo_rootx(),card.winfo_rooty()
            bounds=(max(x,left),max(y,top),min(end_x,left+card.winfo_width()),
                    min(end_y,top+card.winfo_height()))
            if bounds[0]<bounds[2] and bounds[1]<bounds[3]:cards.append(bounds)
        return window,tuple(cards),None

    def handle_routed_wheel(self,delta,source,received_at=None):
        if not delta or not self.routed_wheel_ready(received_at):return
        import win32gui as gui
        if gui.GetForegroundWindow()!=source:return
        background=not popup_has_focus(self.win)
        if background:
            game=foreground_game(self.app.config['game_executables'])
            if game is None or game['hwnd']!=source:return
        cid=self.model.selected
        if self.stage==1:
            steps=(-1 if delta>0 else 1)*max(1,abs(delta)//120)
            changed=self.step_party_skin(cid,steps)
        elif background:
            steps=(-1 if delta>0 else 1)*max(1,abs(delta)//120)
            if self.icon_mode or self.party_view_return is not None:
                changed=self.move_character(steps)
            else:
                changed=self.step_collection_skin(cid,steps)
        else:return
        if background and changed:self.arm_fade()

    def game_handles_wheel(self):
        game=getattr(self.app,'game',None)
        return game is not None and not popup_has_focus(self.win) and game.is_game_foreground()

    def set_display_mode(self,mode):
        self.display_mode=mode
        self.app.config['overlay_display_mode']=mode
        self.app.save_config()
        self.hidden_stage=None
        self.mode_button.configure(text=DISPLAY_MODE_ICONS[mode])
        self.activity()

    def cycle_mode(self):
        self.set_display_mode({'pin':'fade','fade':'hide','hide':'pin'}[self.display_mode])

    def set_window_animation(self,enabled):
        self.app.config['overlay_window_animation']=enabled
        try:self.app.save_config()
        except OSError:
            self.app.config['overlay_window_animation']=self.window_animation
            raise
        self.window_animation=enabled
        if not enabled:self.stop_window_motion(finish=True)

    def arm_fade(self):
        if self.hotkey_closing:return
        self.cancel_fade()
        if self.stage>=0 and not self.capture_hidden and not self.body_hidden and not self.modal and self.display_mode!='pin' and not self.hold_on_hover():
            self.fade_deadline=time.monotonic()+self.fade_seconds
            self.fade_job=self.win.after(self.fade_seconds*1000,self.fade)
    def fade(self,begun=None,*,forced=False):
        self.fade_job=None
        if self.stage<0 or self.capture_hidden or (not forced and (self.display_mode=='pin' or self.modal)):
            self.fade_deadline=None
            return
        if not forced and self.hold_on_hover():
            self.fade_deadline=None
            self.hover_held=True
            self.wake_body()
            self.set_alpha(self.effective_alpha())
            return
        duration=.24 if forced else FADE_DURATION
        compact_only=self.display_mode=='hide' and not forced
        if begun is None:
            begun=time.monotonic()
            if (forced or self.stage in (1,2)) and not self.body_hidden:
                self.body_hidden=True
                self.wheel_visible_since=None
                self.party_focus_request=None
                self.cancel_collection_wheel()
                self.close_all_menu()
                self.collapse_body(duration=duration,begun=begun)
        progress=min(1.,(time.monotonic()-begun)/duration)
        if progress>=1:
            if compact_only:
                self.close_all_menu();self.aux_hidden=[]
                for w in (self.popup,self.editor):
                    if w and w.winfo_exists() and w.state()!='withdrawn':w.withdraw();self.aux_hidden.append(w)
                if not self.body_hidden:
                    self.body_hidden=True;self.collapse_body()
                self.set_alpha(min(.45,self.alpha))
            else:
                self.set_alpha(0.)
                self.hide(keep_toast=not forced)
            return
        target=min(.45,self.alpha) if compact_only else 0.
        if self.stage_surface is None:
            self.set_alpha(target+(self.effective_alpha()-target)*(1-progress))
        for w in (self.popup,self.editor):
            if w and w.winfo_exists():w.attributes('-alpha',max(.02,self.alpha*(1-progress)))
        self.fade_job=self.win.after(self.motion_delay(),lambda:self.fade(begun,forced=forced))
    def wake_body(self):
        if self.body_hidden:
            self.body_hidden=False
            previous=self.hidden_stage
            self.hidden_stage=None
            self.resize_body(refresh=True,previous=previous)
            for w in self.aux_hidden:
                if w.winfo_exists():self.show_window(w)
            self.aux_hidden=[]
        for w in (self.popup,self.editor):
            if w and w.winfo_exists():w.attributes('-alpha',1.)
    def collapse_body(self,*,duration=None,begun=None):
        width,_,x,y=self.stage_geometry or self.win._rsm_geometry
        self.hidden_bar_width,self.hidden_bar_x,self.hidden_bar_y=width,x,y
        self.resize_body(duration=duration,begun=begun)

    def resize_body(self,*,refresh=False,duration=None,begun=None,previous=None):
        if self.layout_preparing or self.live_swap is not None:return
        self.wheel_visible_since=None
        target=self.window_target()
        start=self.stage_geometry or self.win._rsm_geometry
        source=(previous[0] if previous is not None and previous[1][0]==start[0]
                and previous[1][1]>=start[1] else None)
        prepared=source if source is not None and previous[1]==target and previous[2] else None
        if start==target or not self.begin_stage_presentation(visibility_target=target,visible_image=source):
            page=self.page_body
            if refresh:self.refresh_content(animate_rebuild=True)
            if page is self.page_body:
                self.fit_window(animate=True,duration=duration,begun=begun,visibility=True)
            return
        page=self.page_body
        if self.body_hidden and start==self.window_target(expanded=True):
            # Keep a complete scene so a wake need not read a partially painted HWND.
            self.hidden_stage=(self.stage_image,start,True)
            if target[0]==start[0]:
                prepared=self.stage_image.title_bar(target[1])
        if refresh and prepared is None:
            self.refresh_content()
            if page is not self.page_body:return
            target=self.window_target()
            self.size_page(page,*target[:2])
        if prepared is None:
            self.paint_window_size((*target[:2],*self.stage_surface.staging_position))
            self.root.update_idletasks()
            if refresh:self.prepare_visible_previews()
        self.resize_target=target
        deadline=time.monotonic()+.18
        self.resize_job=self.root.after_idle(lambda:self.present_stage(
            page,target,self.window_animation,deadline,duration=duration,begun=begun,
            visibility=True,prepared=prepared))
    def close_aux(self):
        self.release_theme_cover()
        for w in (self.popup,self.editor):
            if w and w.winfo_exists():w.destroy()
        self.popup=None;self.editor=None;self.aux_hidden=[]
    def hide(self,keep_toast=False):
        self.hotkey_closing=False
        self.cancel_card_click()
        self.icon_entry_action=None
        if self.stage>=0:self.last_visible_stage=self.stage
        self.cancel_collection_wheel()
        self.cancel_character_travel()
        self.stop_ime_poll()
        self.stop_window_motion()
        self.wheel_visible_since=self.party_focus_request=None
        if not keep_toast:self.hidden_stage=None
        self.close_all_menu();self.cancel_fade();self.clicks.cancel();self.action_clicks.cancel();self.stage=-1;self.body_hidden=False;self.close_aux()
        if not keep_toast:self.dismiss_toast()
        self.win.withdraw();self.set_alpha(self.alpha)

    def close_from_hotkey(self):
        self.hotkey_hidden=True
        self.transition_focus=None
        self.cancel_fade()
        self.dismiss_toast()
        if not self.window_animation:
            self.hide()
            return
        self.hotkey_closing=True
        self.fade(forced=True)

    def reopen(self):
        if self.capture_hidden:return
        if self.hotkey_closing:
            self.cancel_fade()
            self.hotkey_closing=False
        self.hotkey_hidden=False
        if self.stage<0:
            self.stage=self.last_visible_stage
            fading=self.display_mode=='fade' and self.window_animation and self.stage in (1,2)
            previous=self.hidden_stage
            if fading:
                w,h,x,y,_=window_geometry(self.rect,self.stage,len(self.model.party))
                self.hidden_bar_width=w
                self.hidden_bar_x,self.hidden_bar_y=self.position(w,h,x,y)
                self.body_hidden=True
                self.set_alpha(0.)
            reusable=(fading and self.page_body is not None and not self.page_changed(self.page_body)
                      and self.layout_signature==(self.stage,self.theme,self.scale)
                      and self.win._rsm_geometry==self.window_target())
            if not reusable:self.render()
            if fading:
                self.hidden_stage=previous
                self.show_window()
        self.activity()
        self.show_window()
    def bar_press(self,e):self.bar_drag=(e.x_root-self.win.winfo_x(),e.y_root-self.win.winfo_y())
    def bar_move(self,e):
        if not self.bar_drag:return
        if self.resize_job is not None:self.stop_window_motion(finish=True)
        l,t,r,b=self.rect;w=self.win.winfo_width();h=self.win.winfo_height();dx,dy=self.bar_drag
        x=max(l,min(r-w,e.x_root-dx));y=max(t,min(b-h,e.y_root-dy));self.anchor=(x-l,y-t)
        if self.body_hidden:self.hidden_bar_x=x;self.hidden_bar_y=y
        self.place_window(self.win,w,h,x,y);self.position_toast()
    def bar_release(self,e):self.bar_drag=None
    def position(self,w,h,x,y):
        left,top,right,bottom=self.rect
        if self.anchor is not None:
            x,y=left+self.anchor[0],top+self.anchor[1]
        return max(left,min(right-w,x)),max(top,min(bottom-h,y))
    def hide_capture(self,meta=None,roi=(0.,0.,1.,1.),*,quiet=False):
        if self.hotkey_closing:self.hide()
        self.close_all_menu()
        self.clicks.cancel()
        self.action_clicks.cancel()
        self.capture_fade_deadline=self.fade_deadline if quiet else None
        self.cancel_fade()
        self.cancel_character_travel()
        self.stop_window_motion(finish=True)
        self.capture_hidden=True
        self.wheel_visible_since=self.party_focus_request=None
        self.toast_pending=None
        had_toast=self.toast is not None and self.toast.winfo_viewable()
        self.dismiss_toast()
        visible=self.win.winfo_viewable()
        if visible and meta and len(roi)==4:
            l,t,r,b=meta['client_rect_screen']
            x,y=self.win.winfo_rootx(),self.win.winfo_rooty()
            a,c,d,e=roi
            visible=(x<l+(r-l)*d and x+self.win.winfo_width()>l+(r-l)*a
                     and y<t+(b-t)*e and y+self.win.winfo_height()>t+(b-t)*c)
        self.capture_window_withdrawn=visible
        if visible:
            self.win.withdraw()
        if not (visible or had_toast):
            return 0.
        self.root.update_idletasks()
        try:
            if ctypes.windll.dwmapi.DwmFlush()==0:
                return 0.
        except (AttributeError,OSError):
            pass
        return .10

    def show_capture(self,*,quiet=False):
        self.capture_hidden=False
        msg=self.toast_pending
        self.toast_pending=None
        if self.hotkey_hidden:return
        if quiet:
            if self.stage<0:return
            # Time spent reading the HUD still counts towards the original fade.
            deadline=self.capture_fade_deadline
            if deadline is not None and self.display_mode!='pin':
                now=time.monotonic()
                if now>=deadline:
                    self.fade(begun=now-FADE_DURATION-.001)
                else:
                    self.fade_deadline=deadline
                    self.fade_job=self.win.after(max(1,round((deadline-now)*1000)),self.fade)
            if self.capture_window_withdrawn and self.stage>=0:self.show_window()
            self.mark_window_open()
            return
        if self.stage<0:
            if not msg:return
            if self.party_view_return is not None:self.restore_party_view()
            self.stage=0
            self.render()
        if self.body_hidden:self.wake_body()
        self.fit_window()
        self.show_window()
        self.win.attributes('-topmost',True)
        self.set_alpha(self.effective_alpha())
        self.arm_fade()
        if self.stage>0 and msg:self.show_toast(msg)
    def step(self,delta,*,from_button=False):
        if self.app.busy:return
        if self.popup or (self.editor and self.editor.winfo_exists()):return
        if from_button:self.win.focus_force()
        if self.body_hidden:self.activity();return
        if self.stage<0:stage=0
        else:stage=max(-1,min(2,self.stage+delta))
        if stage==self.stage:return
        self.icon_entry_action=None
        if stage==2:
            party=bool(self.party_collection_enabled and self.party_view_ids())
            if ((party or self.icon_mode)
                    and self.prepare_icon_entry(party,self.model.selected,self.search.get(),
                                                lambda:self.step(delta,from_button=from_button))):
                self.activity()
                return
        self.cancel_fade();self.clicks.cancel();self.action_clicks.cancel()
        if stage<0:self.hide();return
        self.close_all_menu()
        if self.party_view_return is not None and stage!=2:self.restore_party_view()
        if stage==1 and self.model.active:self.model.selected=self.model.active
        self.dismiss_toast()
        if stage==2 and self.party_collection_enabled:self.enter_party_view()
        self.stage=stage
        self.render(animate=True)
        self.show_window()
        self.arm_fade()
    def toggle_theme(self,rebuild_settings=None):
        if self.app.busy or self.theme_cover is not None:return
        window=self.popup if rebuild_settings is not None else None
        self.theme_cover=self.cover_for_theme(window)
        if self.theme_cover is not None:self.hold_live_alpha(True)
        try:
            theme='light' if self.theme=='dark' else 'dark'
            self.app.config['overlay_theme']=theme
            try:self.app.save_config()
            except OSError:
                self.app.config['overlay_theme']=self.theme
                raise
            self.theme=theme
            self.render()
            if rebuild_settings is not None:rebuild_settings()
            self.root.update_idletasks()
            paint_overlay(self.win)
            if window is not None:paint_overlay(window)
        except Exception:
            self.release_theme_cover()
            raise
        cover=self.theme_cover
        if cover is not None:
            deadline=time.monotonic()+.45
            self.root.after_idle(lambda:self.settle_theme(cover,window,deadline))

    def cover_for_theme(self,settings):
        if not self.win.winfo_viewable():return None
        geometry=self.win._rsm_geometry
        width,height,x,y=geometry
        sw,sh,sx,sy=settings._rsm_geometry if settings is not None else geometry
        left,top=min(x,sx),min(y,sy)
        extent=(max(x+width,sx+sw)-left,max(y+height,sy+sh)-top,left,top)
        owner=settings if settings is not None else self.win
        cover=WindowSurface.attach(owner,extent)
        if cover is None:return None
        try:
            cover.present(self.capture_theme_scene(cover,settings,check_theme=False),extent,1.)
            return cover
        except OSError:
            cover.close()
            return None

    def capture_theme_scene(self,cover,settings,*,check_theme=True):
        geometry=self.win._rsm_geometry
        width,height,x,y=geometry
        _,_,left,top=cover.extent
        source=cover if settings is None else WindowSurface.attach(self.win,geometry)
        if source is None:raise OSError('The popup could not be captured')
        try:
            if check_theme:
                main=self.capture_stage_image(source,self.page_body,geometry).image
            else:
                main=source.capture(width,height,self.window_color_key,None)
            opacity=min(.45,self.alpha) if self.body_hidden else self.effective_alpha()
            if opacity<1.:
                # UpdateLayeredWindow takes premultiplied color channels.
                main=main.point([round(value*opacity) for value in range(256)]*4)
            scene=Image.new('RGBA',cover.extent[:2])
            scene.paste(main,(x-left,y-top))
            if settings is not None:
                sw,sh,sx,sy=settings._rsm_geometry
                panel=cover.capture(sw,sh,None,self.c['bg'] if check_theme else None)
                expected=(*ImageColor.getrgb(self.c['panel']),255)
                if check_theme and any(panel.getpixel((1,row))!=expected for row in (sh//4,sh//2,sh-3)):
                    raise OSError('The settings panel has not painted the new theme')
                scene.paste(panel,(sx-left,sy-top))
            return scene
        finally:
            if source is not cover:source.close()

    def settle_theme(self,cover,settings,deadline,previous=None,*,presented=False):
        if self.theme_cover is not cover:return
        try:
            image=self.capture_theme_scene(cover,settings)
        except OSError:
            image=None
            paint_overlay(self.win)
            if settings is not None:paint_overlay(settings)
        if image is not None and previous is not None and image.tobytes()==previous.tobytes():
            if presented:
                self.release_theme_cover()
                return
            try:
                cover.present(image,cover.extent,1.)
                cover.sync()
                presented=True
            except OSError:
                pass
        if time.monotonic()<deadline:
            self.root.after(16,lambda:self.settle_theme(cover,settings,deadline,image,presented=presented))
        else:
            cover.sync()
            self.release_theme_cover()

    def release_theme_cover(self):
        if self.theme_cover is not None:
            self.hold_live_alpha(False)
            self.theme_cover.close()
            self.theme_cover=None
            self.mark_window_open()

    def update_geometry(self):
        meta=game_window(getattr(self.app,'config',{}).get('game_executables',[]),self.game_meta)
        if meta:self.game_meta=meta
        rect=tuple(meta['client_rect_screen']) if meta else (self.rect or (0,0,self.win.winfo_screenwidth(),self.win.winfo_screenheight()))
        changed=rect!=self.rect;self.rect=rect
        if changed:self.party_positions={}
        self.scale=window_geometry(rect,self.stage,len(self.model.party))[4]
        return changed
    def geometry_tick(self):
        if not self.app.busy and not self.hotkey_closing and not self.popup and not (self.editor and self.editor.winfo_exists()):
            if self.update_geometry() and self.stage>=0:
                if self.body_hidden:
                    w,h,x,y,_=window_geometry(self.rect,self.stage,len(self.model.party));self.hidden_bar_width=w;self.hidden_bar_x,self.hidden_bar_y=self.position(w,h,x,y)
                self.render()
        self.root.after(500,self.geometry_tick)
    def size(self):
        return window_geometry(self.rect,self.stage,len(self.model.party))[0:2]
    def remember_scroll(self):
        if self.grid_canvas is not None and self.grid_canvas.winfo_exists():
            self.scroll_value=self.grid_canvas.yview()[0]
    def place_window(self,w,width,height,x,y):
        key=(width,height,x,y)
        if getattr(w,'_rsm_geometry',None)==key:return
        w.geometry(f'{width}x{height}{x:+d}{y:+d}');w._rsm_geometry=key
        if x<0 or y<0:
            try:
                if not w.winfo_ismapped():w.update_idletasks()
                u=ctypes.windll.user32;hwnd=u.GetParent(w.winfo_id()) or w.winfo_id();u.SetWindowPos(hwnd,None,x,y,width,height,0x14)
            except Exception:pass
    def schedule_fit(self):
        if self.fit_job is None:
            def run():self.fit_job=None;self.fit_window()
            self.fit_job=self.root.after_idle(run)
    def window_target(self,*,expanded=False):
        w,h,x,y,_=window_geometry(self.rect,self.stage,len(self.model.party))
        left,top,right,bottom=self.rect
        available=max(1,bottom-top)
        header_height=self.header.winfo_reqheight()+2*self.px(TITLE_BAR_PADDING)
        if self.body_hidden and not expanded:
            w=min(right-left,getattr(self,'hidden_bar_width',w))
            h=header_height
            x=getattr(self,'hidden_bar_x',x)
            y=getattr(self,'hidden_bar_y',y)
        elif self.stage==0:
            body_room=max(1,available-header_height)
            natural=self.status_label.winfo_reqheight()
            self.status_canvas.configure(height=min(body_room,natural),scrollregion=(0,0,w,natural))
            if natural>body_room:self.status_scroll.pack(side='right',fill='y')
            else:self.status_scroll.pack_forget();self.status_canvas.yview_moveto(0)
            h=max(self.px(54),header_height+min(body_room,natural))
        elif self.stage==1:
            chrome=(header_height+self.footer.winfo_reqheight()
                    +2*self.px(2)+2*self.px(3))
            wanted=self.party_body_height()
            shown=min(wanted,max(1,available-chrome))
            # Keep the scrollbar stable while the viewport is in motion.
            visible=wanted>shown
            if self.party_scroll.visible_override!=visible:
                self.party_scroll.visible_override=visible
                self.party_scroll.set(*self.party_canvas.yview())
            self.party_body.configure(height=wanted)
            self.party_canvas.configure(height=shown,scrollregion=(0,0,w,wanted))
            h=chrome+shown
        else:
            h=max(h,header_height+self.footer.winfo_reqheight()+self.px(280))
        h=max(1,min(h,available))
        x,y=self.position(w,h,x,y)
        return w,h,x,y

    def fit_window(self,*,animate=False,duration=None,begun=None,visibility=False):
        if (self.layout_preparing or self.stage_surface is not None or self.live_swap is not None or self.stage<0
                or not hasattr(self,'header') or not self.header.winfo_exists()):return
        target=self.window_target()
        if not self.body_hidden and self.page_body is not None:
            self.size_page(self.page_body,*target[:2])
        self.resize_window(target,animate=animate or self.resize_job is not None,duration=duration,
                           begun=begun,visibility=visibility)

    def body_height(self,window_height):
        header=self.header.winfo_reqheight()+2*self.px(TITLE_BAR_PADDING)
        return max(1,window_height-header)

    def size_page(self,page,width,window_height):
        extent=(width,self.body_height(window_height))
        if getattr(page,'extent',None)!=extent:
            page.extent=extent
            page.place_configure(width=extent[0],height=extent[1])
        if page.stage==1:
            footer=page.party_footer
            height=footer.winfo_reqheight()+2*self.px(2)
            if getattr(page,'footer_height',None)!=height:
                page.footer_height=height
                page.footer_space.configure(height=height)

    def place_party_footer(self,page,width,height):
        if page is None or page.stage!=1:return
        full_width,full_height=page.extent
        visible_height=min(full_height,self.body_height(height))
        footer_height=page.footer_height
        box=(min(0,width-full_width),max(0,visible_height-footer_height),full_width,footer_height)
        if box==getattr(page,'footer_box',None):return
        page.footer_box=box
        x,y,w,h=box
        page.party_footer.place(x=x,y=y,width=w,height=h)
        page.party_footer.lift()

    def paint_window_size(self,geometry):
        width,height,x,y=geometry
        clip=self.window_clip
        if clip is not None and clip.frame(width,height,x,y):
            self.win._rsm_geometry=geometry
            self.layout_header_controls(width)
        else:
            if clip is not None:self.finish_window_clip(geometry)
            self.place_window(self.win,*geometry)
        self.place_party_footer(self.page_body,width,height)
        self.place_party_footer(self.outgoing_page,width,height)

    def start_window_clip(self,start,target):
        extent=tuple(max(a,b) for a,b in zip(start[:2],target[:2]))
        if self.window_clip_extent is None:
            clip=WindowClip.attach(self.win)
            if clip is None or not clip.clip(*start[:2]):return
            self.window_clip=clip
            self.layout_header_controls(start[0])
        else:
            extent=tuple(max(a,b) for a,b in zip(extent,self.window_clip_extent))
            if extent==self.window_clip_extent:return
        self.window_clip_extent=extent
        self.place_window(self.win,*extent,*start[2:])
        self.root.update_idletasks()
        self.win._rsm_geometry=start

    def finish_window_clip(self,geometry):
        clip=self.window_clip
        if clip is None:return
        self.window_clip=None
        self.window_clip_extent=None
        clip.finish(geometry)
        self.win._rsm_geometry=None
        self.place_window(self.win,*geometry)
        self.layout_header_controls()

    def layout_header_controls(self,width=None):
        padding=self.px(8)
        title_margin=self.header_controls.winfo_reqwidth()+2*padding
        if width is None:
            self.header_controls.place(relx=1,x=0,rely=.5,anchor='e')
            self.header_title.place(x=padding,rely=.5,anchor='w',relwidth=1,width=-title_margin)
        else:
            self.header_controls.place_configure(relx=0,x=width)
            self.header_title.place_configure(relwidth=0,width=max(1,width-title_margin))

    def show_navigation(self,*,moving=False):
        if not hasattr(self,'collapse_button'):return
        for button,symbol,available in ((self.collapse_button,'❮',self.stage>0),
                                        (self.expand_button,'❯',self.stage<2)):
            visible=available and not moving
            text,state=(symbol,'normal') if visible else (' ','disabled')
            if button.cget('text')!=text or button.cget('state')!=state:
                button.configure(text=text,state=state,bg=self.c['tile'] if visible else self.c['bg'])

    def stop_window_motion(self,*,finish=False):
        if self.resize_job is not None:self.root.after_cancel(self.resize_job)
        self.resize_job=None
        if self.live_swap is not None:
            self.publish_live_stage()
            return
        if self.stage_surface is not None:
            if self.resize_target is not None:self.move_stage_window(self.resize_target)
            self.finish_stage_presentation()
            return
        if finish and self.resize_target is not None:
            self.paint_window_size(self.resize_target)
        if self.window_clip is not None:
            self.finish_window_clip(self.win._rsm_geometry)
        self.resize_target=None
        self.finish_window_motion()

    def reverse_collection_motion(self):
        if (self.resize_job is None or self.outgoing_page is None or self.page_body is None
                or {self.stage,self.page_body.stage}!={1,2}):return False
        self.root.after_cancel(self.resize_job)
        self.resize_job=self.resize_target=None
        # Keep the presented page and the native clip while the new target is prepared.
        if self.pending_page is not None:
            discarded=self.pending_page
            self.page_body=self.outgoing_page
        else:
            discarded=self.outgoing_page
        self.pending_page=self.outgoing_page=None
        self.root.after_idle(discarded.destroy)
        return True

    def finish_window_motion(self):
        outgoing=self.outgoing_page
        self.outgoing_page=None
        if self.pending_page is not None:
            self.show_stage_page(self.pending_page)
            self.pending_page=None
        if outgoing is not None:
            # Placement and geometry updates are queued by Tk. Leave the previous
            # page in place until the destination is ready to cover it.
            self.root.after_idle(outgoing.destroy)
        self.show_navigation()
        self.mark_window_open()

    def show_stage_page(self,page):
        page.place_configure(x=0,y=0)
        page.lift()
        self.header_title.configure(text='RSM '+['Status','Party','Collection'][page.stage])

    def disable_outgoing_input(self,widget):
        tags=widget.bindtags()
        if OUTGOING_PAGE not in tags:widget.bindtags((OUTGOING_PAGE,*tags))
        for child in widget.winfo_children():
            self.disable_outgoing_input(child)

    def resize_window(self,target,*,animate,duration=None,begun=None,visibility=False):
        animate=animate and self.window_animation
        if self.resize_job is not None:
            if animate and self.resize_target==target:return
            self.root.after_cancel(self.resize_job)
            self.resize_job=None
            if not (animate and visibility):self.finish_window_clip(self.win._rsm_geometry)
        start=getattr(self.win,'_rsm_geometry',None)
        if start!=target:self.wheel_visible_since=None
        if not animate or not self.win.winfo_ismapped() or start is None or start==target:
            self.resize_target=None
            self.paint_window_size(target)
            self.finish_window_clip(target)
            self.finish_window_motion()
            self.position_toast()
            return
        self.resize_target=target
        self.show_navigation(moving=not visibility)
        started=begun
        travel=max(abs(target[0]-start[0]),abs(target[1]-start[1]))
        if duration is None:duration=min(.34,.17+travel*.00020)
        def finish():
            self.finish_window_clip(target)
            self.resize_job=None;self.resize_target=None
            self.finish_window_motion()
            self.position_toast()
        def tick():
            now=time.monotonic()
            fraction=min(1.,(now-started)/duration)
            geometry=eased_geometry(start,target,fraction)
            self.paint_window_size(geometry)
            if fraction<1:
                delay=next_frame_delay(time.monotonic(),started,self.motion_delay())
                self.resize_job=self.root.after(delay,tick)
            else:self.resize_job=self.root.after_idle(finish)
        def begin():
            nonlocal started
            continuing=self.window_clip is not None
            if self.outgoing_page is not None or visibility:
                self.start_window_clip(start,target)
            if visibility and not self.body_hidden:
                self.prepare_visible_previews()
            if not continuing:paint_overlay(self.win)
            if started is None:started=time.monotonic()
            tick()
        self.resize_job=self.root.after_idle(begin)

    def party_body_height(self):
        if not self.party_cards:
            return max(self.px(36),self.party_body.winfo_reqheight())
        return max(self.party_positions[cid][1]+parts[0].winfo_reqheight()
                   for cid,parts in self.party_cards.items())+self.px(7)

    def page_changed(self,page):
        return page.stage!=self.stage or (
            page.stage==2 and page.party_view!=(self.party_view_return is not None))

    def begin_live_stage(self):
        if (self.window_animation or self.body_hidden or self.stage<0 or self.page_body is None
                or not self.page_changed(self.page_body) or not self.win.winfo_ismapped()
                or self.resize_job is not None or self.stage_surface is not None):return False
        swap=LiveStageSwap.attach(self.win)
        if swap is None:return False
        self.cancel_fade()
        self.stage_geometry=self.win._rsm_geometry
        self.transition_focus=remember_popup_focus(self.win)
        self.win=self.make_main_window(withdraw=True)
        self.win.attributes('-alpha',self.effective_alpha())
        self.last_alpha=self.effective_alpha()
        self.live_swap=swap
        self.body_host=self.page_body=None
        self.header_key=self.window_backdrop=None
        self.window_color_key=None
        del self.header
        return True

    def prepare_visible_previews(self):
        canvas=self.icon_canvas
        if self.stage==2 and canvas is not None and not canvas.party_view:
            self.cancel_icon_previews(canvas)
            self.load_icon_previews(canvas,prepare=True)
            self.root.update_idletasks()

    def prepare_live_stage(self,deadline):
        self.root.update_idletasks()
        canvas=self.icon_canvas
        if canvas is not None and not hasattr(canvas,'row_positions'):
            self.icon_panel()
            if not hasattr(canvas,'row_positions') and time.monotonic()<deadline:
                self.resize_job=self.root.after(5,lambda:self.prepare_live_stage(deadline))
                return
        self.prepare_visible_previews()
        incoming=self.win
        swap=self.live_swap
        target=self.resize_target
        if swap.cover is None:
            swap.cover=WindowSurface.attach(incoming,target)
            paint_overlay(incoming)
        surface=swap.cover
        if surface is not None:
            try:
                image=self.capture_stage_image(surface,self.page_body,target)
                self.hold_live_alpha(True)
                surface.present(image.image,target,self.effective_alpha())
            except OSError:
                self.hold_live_alpha(False)
                if time.monotonic()<deadline:
                    self.resize_job=self.root.after(5,lambda:self.prepare_live_stage(deadline))
                    return
            else:
                self.display_live_stage(image,target)
                return
        self.publish_live_stage()

    def display_live_stage(self,image,target):
        swap=self.live_swap
        self.stage_surface=swap.cover
        swap.cover=None
        self.stage_image=image
        self.stage_geometry=target
        self.stage_alpha=self.effective_alpha()
        self.publish_live_stage()
        self.resize_target=target
        self.queue_stage_settle(image,target)

    def live_stage_body_ready(self,image):
        origin_x,origin_y=self.win.winfo_rootx(),self.win.winfo_rooty()
        viewport_top=self.party_canvas.winfo_rooty()-origin_y
        viewport_end=viewport_top+self.party_canvas.winfo_height()
        for _,_,_,thumb,*_ in self.party_cards.values():
            x=thumb.winfo_rootx()-origin_x
            y=thumb.winfo_rooty()-origin_y+thumb.winfo_height()//2
            if not (max(0,viewport_top)<=y<min(image.height,viewport_end)):continue
            samples=[x+thumb.winfo_width()*fraction//4 for fraction in (1,2,3)]
            pixels=[image.getpixel((px,y)) for px in samples if 0<=px<image.width]
            if pixels and not any(pixel[3] for pixel in pixels):return False
        return True

    def publish_live_stage(self):
        swap=self.live_swap
        target=self.resize_target
        incoming=self.win
        published=swap.present(incoming,target,covered=self.stage_surface is not None)
        if published:
            incoming._rsm_geometry=target
        else:
            self.place_window(incoming,*target)
            self.root.update_idletasks()
        if popup_has_focus(swap.outgoing):
            incoming.focus_force()
        self.live_swap=None
        self.resize_job=self.resize_target=None
        if swap.cover is not None:swap.cover.close()
        swap.outgoing.destroy()
        if self.stage_surface is not None:return
        self.stage_geometry=None
        self.finish_popup_focus()
        self.mark_window_open()
        self.position_toast()
        self.schedule_fit()

    def capture_stage_image(self,surface,page,geometry):
        picture=surface.capture(*geometry[:2],self.window_color_key,self.c['bg'])
        nav=self.expand_button.master
        footer=page.footer_height if page.stage==1 else 0
        background=(*ImageColor.getrgb(self.c['bg']),255)
        header=self.header.winfo_height()
        origin,top=self.win.winfo_rootx(),self.win.winfo_rooty()
        scroll_tracks=[]
        controls_left=self.header_controls.winfo_rootx()-origin
        title_width=self.header_title.winfo_rootx()-origin+self.header_title.winfo_reqwidth()
        navigation_left=nav.winfo_rootx()-self.header_controls.winfo_rootx()

        def painted(widget,x,y,*colors):
            x+=widget.winfo_rootx()-origin
            y+=widget.winfo_rooty()-top
            if not (0<=x<picture.width and 0<=y<picture.height):return True
            return picture.getpixel((x,y)) in {(*ImageColor.getrgb(color),255) for color in colors}

        # A resized HWND can return a new border with children drawn at the old size.
        # Check the real chrome and the far side of both Collection panels.
        for button in (self.close_button,self.collapse_button,self.expand_button):
            if not painted(button,2,2,button.cget('bg'),button.cget('activebackground')):
                raise OSError('The popup controls have not painted yet')
        if page.stage==1 and picture.height>header and not self.live_stage_body_ready(picture):
            raise OSError('The Party thumbnails have not painted yet')
        if page.stage==2 and picture.height>header:
            width,height=picture.size
            if any(picture.getpixel((x,y))!=background
                   for x in (0,width-1) for y in (header,height//2,height-1)):
                raise OSError('The Collection surface has an incomplete border')
            if not painted(self.gridparent,self.gridparent.winfo_width()-3,1,self.c['panel']):
                raise OSError('The Collection skin panel has not painted yet')
            canvas=self.list_canvas
            if canvas.winfo_width()>24 and any(
                    not painted(canvas,canvas.winfo_width()-12,canvas.winfo_height()*i//4,
                                self.c['panel'],self.c['tile'],self.c['accent']) for i in (1,2,3)):
                raise OSError('The Collection character panel has not painted yet')
            tracks=[self.list_scroll]
            if self.grid_canvas is not None:tracks.append(self.grid_scroll)
            for track in tracks:
                left=track.winfo_rootx()-origin;upper=track.winfo_rooty()-top
                right=left+track.winfo_width();lower=upper+track.winfo_height()
                if not (0<=left<right<=width and header<=upper<lower<=height):continue
                scroll_tracks.append((left,upper,right,lower))
                if not painted(track,0,track.winfo_height()-1,self.c['panel']):
                    raise OSError('The Collection scrollbar track has not painted yet')
                if track.thumb_box is not None:
                    x0,y0,x1,y1=track.thumb_box
                    if not painted(track,int((x0+x1)/2),int((y0+y1)/2),self.c['muted']):
                        raise OSError('The Collection scrollbar thumb has not painted yet')
        if 0<=title_width<controls_left<=picture.width:
            picture.paste(background,(title_width,0,controls_left,header))
        return StageImage(picture,header,self.header_controls.winfo_width(),
                          nav.winfo_width(),footer,background,controls_left=controls_left,
                          title_width=title_width,navigation_left=navigation_left,scroll_tracks=tuple(scroll_tracks))

    def begin_stage_presentation(self,*,visibility_target=None,visible_image=None):
        if self.stage_surface is not None:
            if self.resize_job is not None:self.root.after_cancel(self.resize_job)
            self.resize_job=self.resize_target=None
            self.discard_next_surface()
            self.move_stage_window((*self.win._rsm_geometry[:2],*self.stage_surface.staging_position))
            self.hold_live_alpha(False)
            return True
        page=self.page_body
        if (page is None or self.resize_job is not None or not self.win.winfo_ismapped()
                or (visibility_target is None and (not self.page_changed(page) or self.body_hidden))):
            return False
        geometry=self.win._rsm_geometry
        bounds=[geometry]
        if visibility_target is not None:bounds.append(visibility_target)
        for stage in range(3):
            width,height,x,y,_=window_geometry(self.rect,stage,len(self.model.party))
            bounds.append((width,height,*self.position(width,height,x,y)))
        left=min(x for _,_,x,_ in bounds)
        top=min(y for _,_,_,y in bounds)
        right=max(x+width for width,_,x,_ in bounds)
        bottom=max(y+height for _,height,_,y in bounds)
        surface=WindowSurface.attach(self.win,(right-left,bottom-top,left,top))
        if surface is None:return False
        try:
            opacity=getattr(self,'last_alpha',self.effective_alpha())
            if visible_image is not None:
                stage_image=visible_image
                frame=stage_image.crop(*geometry[:2],keep_navigation=True)
            else:
                stage_image=self.capture_stage_image(surface,page,geometry)
                frame=stage_image.image
            surface.present(frame,geometry,opacity)
        except OSError:
            surface.close()
            return False
        self.stage_surface=surface
        self.stage_image=stage_image
        self.stage_geometry=geometry
        self.stage_alpha=opacity
        self.transition_focus=remember_popup_focus(self.win)
        self.move_stage_window((*geometry[:2],*surface.staging_position))
        surface.sync()
        return True

    def finish_stage_presentation(self):
        surface=self.stage_surface
        self.stage_surface=self.stage_image=self.stage_geometry=None
        self.resize_job=self.resize_target=None
        self.discard_next_surface()
        self.hold_live_alpha(False)
        surface.close()
        self.finish_popup_focus()
        self.mark_window_open()
        self.position_toast()
        self.schedule_fit()

    def finish_popup_focus(self):
        snapshot=self.transition_focus
        self.transition_focus=None
        restore_popup_focus(self.win,snapshot)

    def release_stage_surface(self,event):
        if event.widget is self.win:
            if self.live_swap is not None and self.live_swap.cover is not None:
                self.live_swap.cover.close()
            self.discard_next_surface()
            if self.stage_surface is not None:
                self.stage_surface.close()
                self.stage_surface=None

    def discard_next_surface(self):
        if self.stage_next_surface is not None:
            self.stage_next_surface.close()
            self.stage_next_surface=None

    def move_stage_window(self,geometry):
        if self.win._rsm_geometry==geometry:return
        if (self.win._rsm_geometry[:2]==geometry[:2]
                and self.stage_surface.move_owner(*geometry[2:])):
            self.win._rsm_geometry=geometry
        else:
            self.paint_window_size(geometry)
            self.root.update_idletasks()

    def hand_off_stage(self,image,target,opacity):
        surface=self.stage_surface
        replacement=self.stage_next_surface
        if replacement is not None:
            try:
                replacement.present(image.image,target,opacity)
                self.stage_surface=replacement
                self.stage_next_surface=surface
                replacement.keep_above_owner()
            except OSError:self.discard_next_surface()
        if self.stage_surface is surface:
            try:surface.present(image.image,target,opacity)
            except OSError:pass
        self.stage_surface.sync()
        self.stage_image=image
        self.stage_geometry=target
        self.stage_alpha=opacity
        self.discard_next_surface()
        self.hold_live_alpha(True)
        self.move_stage_window(target)
        self.stage_surface.keep_above_owner()
        self.queue_stage_settle(image,target)

    def queue_stage_settle(self,image,target):
        if self.page_body.stage==2:
            # These child windows can be invalidated again by the native move.
            paint_overlay(self.win)
        deadline=time.monotonic()+.18
        self.resize_job=self.root.after_idle(lambda:self.settle_stage(image,target,deadline))

    def settle_stage(self,image,target,deadline,*,repainted=False):
        try:
            live=self.capture_stage_image(self.stage_surface,self.page_body,target)
            ready=image.matches(live.image)
        except OSError:
            ready=False
        if not ready and time.monotonic()<deadline:
            self.resize_job=self.root.after(6,lambda:self.settle_stage(image,target,deadline,repainted=repainted))
            return
        if not ready and not repainted:
            paint_overlay(self.win)
            self.root.update_idletasks()
            until=time.monotonic()+.08
            self.resize_job=self.root.after_idle(lambda:self.settle_stage(image,target,until,repainted=True))
            return
        if ready and self.page_body.stage==2:self.stage_surface.sync()
        self.finish_stage_presentation()

    def present_stage(self,page,target,animate,deadline,*,duration=None,begun=None,visibility=False,prepared=None):
        surface=self.stage_surface
        start=self.stage_geometry
        try:
            if prepared is None:
                paint_overlay(self.win)
                self.root.update_idletasks()
                next_image=self.capture_stage_image(surface,page,target)
            else:next_image=prepared
        except OSError:
            if time.monotonic()<deadline:
                self.resize_job=self.root.after(6,lambda:self.present_stage(
                    page,target,animate,deadline,duration=duration,begun=begun,visibility=visibility))
                return
            self.move_stage_window(target)
            self.finish_stage_presentation()
            return
        if target[0]<=start[0] and target[1]<=start[1]:
            moving_image=self.stage_image
        elif target[0]>=start[0] and target[1]>=start[1]:
            moving_image=next_image
        else:
            animate=False
            moving_image=next_image

        opacity=self.effective_alpha()
        if visibility and self.body_hidden:
            opacity=min(.45,self.alpha) if self.display_mode=='hide' and not self.hotkey_closing else 0.
        if not animate or target==start:
            width,height,x,y=target
            sw,sh,sx,sy=start
            if (page.stage==2 and self.effective_alpha()==1. and x<=sx and y<=sy
                    and x+width>=sx+sw and y+height>=sy+sh):
                # The opaque Collection can cover the previous surface before it is retired.
                replacement=WindowSurface.attach(self.win,surface.extent)
                if replacement is not None:
                    try:
                        replacement.present(next_image.image,target,self.effective_alpha(),staging=True)
                        self.stage_next_surface=replacement
                    except OSError:replacement.close()
            self.resize_job=self.root.after_idle(lambda:self.hand_off_stage(next_image,target,opacity))
            return

        self.resize_target=target
        travel=max(abs(a-b) for a,b in zip(start[:2],target[:2]))
        if duration is None:duration=min(.30,.145+travel*.00019)
        began=time.monotonic() if begun is None else begun
        initial_alpha=self.stage_alpha

        def frame():
            now=time.monotonic()
            progress=min(1.,(now-began)/duration)
            geometry=eased_geometry(start,target,progress)
            if progress>=1:
                self.hand_off_stage(next_image,target,opacity)
                return
            try:
                picture=moving_image.crop(*geometry[:2],keep_navigation=visibility)
                alpha=initial_alpha+(opacity-initial_alpha)*progress if visibility else opacity
                surface.present(picture,geometry,alpha)
            except OSError:
                self.move_stage_window(target)
                self.finish_stage_presentation()
                return
            self.stage_geometry=geometry
            self.stage_image=moving_image
            self.stage_alpha=alpha
            delay=next_frame_delay(time.monotonic(),began,self.motion_delay())
            self.resize_job=self.root.after(delay,frame)

        self.resize_job=self.root.after(1,frame)

    def render(self,*,animate=False):
        self.wheel_visible_since=None
        animate=animate and self.window_animation
        if self.page_body is not None and self.page_changed(self.page_body) and popup_has_focus(self.win):
            # The focused search field can belong to the page about to be destroyed.
            self.win.focus_set()
        if self.live_swap is not None:
            if self.resize_job is not None:self.root.after_cancel(self.resize_job)
            self.resize_job=None
            if self.live_swap.cover is not None:
                self.live_swap.cover.close()
                self.live_swap.cover=None
        elif not self.begin_live_stage():
            self.begin_stage_presentation()
            if self.stage_surface is None and self.resize_job is not None:
                if not (animate and self.reverse_collection_motion()):self.stop_window_motion()
        self.layout_preparing=True
        try:
            self.build_page(animate)
        except Exception:
            if self.stage_surface is not None:
                self.move_stage_window((*self.win._rsm_geometry[:2],*self.stage_geometry[2:]))
                self.finish_stage_presentation()
            raise
        finally:
            self.layout_preparing=False
        self.schedule_fit()
        self.root.after_idle(self.mark_window_open)

    def build_page(self,animate):
        self.hidden_stage=None
        self.cancel_card_click()
        self.party_row_click=None
        self.cancel_party_emphasis()
        self.card_drag=None
        self.cancel_collection_wheel()
        self.cancel_character_travel()
        self.stop_ime_poll()
        self.search_entry=None
        self.close_all_menu()
        self.remember_scroll()
        self.clicks.cancel()
        self.action_clicks.cancel()
        self.draw_epoch+=1
        self.debug_buttons={}
        self.pack_buttons={}
        self.layout_signature=None
        self.party_cards={}
        self.list_items={}
        self.grid_cards={}
        self.grid_key=None
        self.grid_page=None
        self.grid_canvas=None
        self.icon_canvas=None
        self.party_detail_canvas=None
        self.icon_drag=None
        if self.stage<0:return

        # The Party layout alone needs a transparent backdrop. Change the key while the live window is staged.
        wants_key=self.transparent_key if self.stage==1 else None
        can_change_key=self.body_host is None or self.stage_surface is not None or self.win.state()=='withdrawn'
        if can_change_key and self.window_color_key!=wants_key:
            try:
                self.win.attributes('-transparentcolor',wants_key or '')
                self.window_color_key=wants_key
            except tk.TclError:
                pass
        backdrop=self.window_color_key or self.c['bg']
        if getattr(self,'window_backdrop',None)!=backdrop:
            self.win.configure(bg=backdrop)
            self.window_backdrop=backdrop
        self.party_bg=backdrop if self.stage==1 else self.c['bg']
        proposed=window_geometry(self.rect,self.stage,len(self.model.party))
        w,h,x,y,_=proposed
        x,y=self.position(w,h,x,y)
        if self.win.state()=='withdrawn':
            location=self.live_swap.staging if self.live_swap is not None else (x,y)
            self.place_window(self.win,w,h,*location)

        header_key=(self.theme,self.scale)
        keep_header=getattr(self,'header_key',None)==header_key and self.header.winfo_exists()
        old_page=self.page_body
        if not keep_header:
            if hasattr(self,'header') and self.header.winfo_exists():
                self.header.destroy()
            self.header_key=header_key
            header=self.header=tk.Frame(self.win,bg=self.c['bg'],height=self.px(21))
            header.pack_propagate(False)
            if self.body_host is not None:
                header.pack(before=self.body_host,fill='x',ipadx=self.px(4),ipady=self.px(TITLE_BAR_PADDING))
            else:
                header.pack(fill='x',ipadx=self.px(4),ipady=self.px(TITLE_BAR_PADDING))
            controls=self.header_controls=tk.Frame(header,bg=self.c['bg'])
            self.close_button=self.button(controls,'✕',self.hide,padx=6)
            self.close_button.pack(side='right',padx=2)
            self.settings_button=self.button(controls,'⛭',self.open_settings,padx=6)
            self.settings_button.pack(side='right',padx=2)
            self.mode_button=self.button(controls,DISPLAY_MODE_ICONS[self.display_mode],self.cycle_mode,padx=4)
            self.mode_button.pack(side='right',padx=2)
            nav=tk.Frame(controls,bg=self.c['bg'])
            nav.pack(side='right')
            self.collapse_button=self.button(nav,'❮',lambda:self.step(-1,from_button=True),padx=7)
            self.expand_button=self.button(nav,'❯',lambda:self.step(1,from_button=True),padx=7)
            self.collapse_button.grid(row=0,column=0,padx=2,sticky='ew')
            self.expand_button.grid(row=0,column=1,padx=2,sticky='ew')
            nav.grid_columnconfigure(0,minsize=self.collapse_button.winfo_reqwidth()+4)
            nav.grid_columnconfigure(1,minsize=self.expand_button.winfo_reqwidth()+4)
            nav.grid_rowconfigure(0,minsize=max(self.collapse_button.winfo_reqheight(),self.expand_button.winfo_reqheight()))
            title=self.header_title=self.label(header,'',bg=self.c['bg'],font=('Segoe UI',11,'bold'),anchor='w')
            for widget in (header,title):
                widget.bind('<ButtonPress-1>',self.bar_press)
                widget.bind('<B1-Motion>',self.bar_move)
                widget.bind('<ButtonRelease-1>',self.bar_release)
                widget.bind('<Enter>',self.pointer_activity)

        if self.body_host is None:
            self.body_host=tk.Frame(self.win,bg=backdrop)
            self.body_host.pack(fill='both',expand=True)
        elif self.body_host.cget('bg')!=backdrop:
            self.body_host.configure(bg=backdrop)
        # Realize the next page outside the clipped viewport before moving it in.
        page=self.page_body=tk.Frame(self.body_host,bg=self.party_bg)
        page.stage=self.stage
        page.party_view=self.party_view_return is not None
        page.place(x=max(w,self.body_host.winfo_width())+1,y=0,width=w,height=max(1,h-self.px(27)))
        if self.stage==0:
            area=tk.Frame(page,bg=self.c['panel'])
            area.pack(fill='both',expand=True)
            self.status_canvas=tk.Canvas(area,bg=self.c['panel'],bd=0,highlightthickness=0,width=w-self.px(14))
            self.status_canvas.pack(side='left',fill='both',expand=True)
            self.status_scroll=ttk.Scrollbar(area,orient='vertical',command=self.status_canvas.yview)
            self.status_canvas.configure(yscrollcommand=self.status_scroll.set)
            self.status_label=self.label(self.status_canvas,textvariable=self.message,bg=self.c['panel'],
                fg=self.c['text'],anchor='nw',justify='left',wraplength=max(30,w-self.px(34)),
                padx=self.px(9),pady=self.px(8),font=('Segoe UI',11))
            self.status_canvas.create_window(0,0,window=self.status_label,anchor='nw',width=w-self.px(14))
            self.status_label.bind('<MouseWheel>',lambda e:self.status_canvas.yview_scroll(-1 if e.delta>0 else 1,'units'))
        else:
            self.build_footer(page,w)
            if self.stage==1:self.party_panel(page)
            else:self.collection_panel(page)
            self.layout_signature=(self.stage,self.theme,self.scale)
        self.root.update_idletasks()
        if not keep_header:
            self.header.configure(height=max(self.header_controls.winfo_reqheight(),self.header_title.winfo_reqheight()))
            self.layout_header_controls()
        expanded=self.window_target(expanded=True)
        self.size_page(page,*expanded[:2])
        self.place_party_footer(page,*expanded[:2])
        if self.stage==2 and not page.party_view:
            self.root.update_idletasks()
            self.reveal_collection_character(at_top=True)
        target=self.window_target() if self.body_hidden else expanded
        if self.live_swap is not None:
            self.show_stage_page(page)
            self.show_navigation()
            self.paint_window_size((*target[:2],*self.live_swap.staging))
            if old_page is not None:old_page.destroy()
            self.show_window()
            self.resize_target=target
            deadline=time.monotonic()+.23
            self.resize_job=self.root.after_idle(lambda:self.prepare_live_stage(deadline))
            return
        self.root.update_idletasks()
        self.prepare_visible_previews()
        current=getattr(self.win,'_rsm_geometry',target)
        if self.stage_surface is not None:
            self.paint_window_size((*target[:2],*self.stage_surface.staging_position))
            self.root.update_idletasks()
            self.show_stage_page(page)
            self.mode_button.configure(text=DISPLAY_MODE_ICONS[self.display_mode])
            self.show_navigation()
            self.root.update_idletasks()
            old_page.destroy()
            self.root.update_idletasks()
            paint_overlay(self.win)
            self.root.update_idletasks()
            self.resize_target=target
            deadline=time.monotonic()+.12
            self.resize_job=self.root.after_idle(lambda:self.present_stage(page,target,animate,deadline))
            return
        self.outgoing_page=old_page
        changing_size=animate and self.win.winfo_ismapped() and current!=target
        if old_page is not None and changing_size:
            self.disable_outgoing_input(old_page)
        self.place_party_footer(page,*current[:2])
        if (old_page is not None and old_page.stage>page.stage
                and (target[0]<current[0] or target[1]<current[1])):
            # Present the smaller page once the viewport has been resized.
            self.pending_page=page
        else:
            self.show_stage_page(page)
        self.mode_button.configure(text=DISPLAY_MODE_ICONS[self.display_mode])
        self.show_navigation(moving=changing_size)
        opacity=self.effective_alpha()
        if self.body_hidden:
            opacity=min(.45,self.alpha) if self.display_mode=='hide' else 0.
        self.set_alpha(opacity)
        # The pages keep their measured size. The parent clips the prepared layers.
        if animate and current!=target:self.root.update_idletasks()
        self.resize_window(target,animate=animate)

    def build_footer(self,page,width):
        footer=self.footer=tk.Frame(page,bg=self.c['bg'])
        if self.stage==1:
            page.party_footer=footer
            page.footer_space=tk.Frame(page,bg=self.party_bg,height=1)
            page.footer_space.pack(side='bottom',fill='x')
            controls=tk.Frame(footer,bg=self.c['bg'])
            controls.pack(side='right',padx=self.px(6))
            compact=dict(font=('Segoe UI',9),padx=self.px(4),pady=self.px(1))
            self.all_button=self.button(controls,'ALL',self.open_all_menu,**compact)
            self.all_button.bind('<Enter>',lambda event:self.open_all_menu())
            self.party_form_button=self.button(controls,'파티 편성',self.open_party_composition,**compact)
            self.party_form_button.bind('<Enter>',lambda event:self.open_party_composition())
            apply=self.button(controls,'적용 · F10',lambda:self.app.overlay_reload(explicit=True),**compact)
            for column,button in enumerate((self.all_button,self.party_form_button,apply)):
                controls.grid_columnconfigure(column,weight=1,uniform='party_actions',minsize=self.px(63))
                button.grid(row=0,column=column,sticky='nsew',padx=self.px(2))
        else:
            footer.pack(side='bottom',fill='x',ipady=self.px(2))
            self.button(footer,'적용 · F10',lambda:self.app.overlay_reload(explicit=True),padx=6).pack(side='right',padx=self.px(6))
            self.party_view_button=self.button(footer,'📖',self.toggle_party_view,padx=5,pady=self.px(2),
                **self.party_view_colors(page.party_view))
            self.party_view_button.pack(side='right',padx=self.px(2))
        wrap=max(30,width-self.px(215 if self.stage==1 else 145))
        self.footer_text=self.label(footer,self.party_footer_status(),bg=self.c['bg'],fg=self.c['muted'],
                                    justify='left',wraplength=wrap,font=('Segoe UI',9 if self.stage==1 else 10))
        self.footer_text.pack(side='left',padx=self.px(8))
    def refresh_content(self,cid=None,*,invalidate=True,animate_rebuild=False):
        # Ordinary navigation never tears down the overlay window or title bar.
        if self.hidden_stage is not None:
            image,geometry,_=self.hidden_stage
            self.hidden_stage=(image,geometry,False)
        if invalidate:
            if self.applied_preview is not None and cid in (None,self.applied_preview[0]):
                self.applied_preview=None
            if self.list_skin_motion is not None:self.cancel_collection_wheel()
            if cid is None:self.skin_snapshot.clear()
            else:self.skin_snapshot.pop(cid,None)
        if self.body_hidden or self.stage<0:return
        if self.layout_signature!=(self.stage,self.theme,self.scale):self.render(animate=animate_rebuild);return
        if self.stage==1 and getattr(self,'party_body',None) and self.party_body.winfo_exists():
            if set(self.party_cards)!=set(self.model.party):self.render(animate=animate_rebuild);return
            self.update_party_cards()
        elif self.stage==2 and getattr(self,'gridparent',None) and self.gridparent.winfo_exists():
            if self.model.selected not in getattr(self,'filtered',[]) or (self.party_view_return is not None and self.filtered!=self.party_view_ids()):self.fill_list()
            else:self.draw_list();self.fill_grid()
        else:self.render(animate=animate_rebuild);return
        self.footer_text.configure(text=self.party_footer_status())
        self.schedule_fit()

    def refresh_catalog(self):
        self.cache.clear()
        self.clear_icon_entry_sources()
        self.preview_paths.clear()
        self.skin_snapshot.clear()
        self.party_pack_previews.clear()
        self.icon_sources.clear()
        self.grid_key=None
        for card,_,_,thumb,*_ in self.party_cards.values():
            card.signature=None
            thumb.signature=None
        if self.stage==2 and not self.body_hidden and self.layout_signature==(self.stage,self.theme,self.scale):
            self.fill_list()
        else:
            self.refresh_content()

    def refresh_field_selection(self):
        if self.hidden_stage is not None:
            image,geometry,_=self.hidden_stage
            self.hidden_stage=(image,geometry,False)
        if self.body_hidden or self.stage not in (1,2):return
        if self.stage==1:
            if (set(self.party_cards)!=set(self.model.party) or
                    any(not getattr(items[0],'signature',None) for items in self.party_cards.values())):
                self.refresh_content(invalidate=False)
                return
            for cid,(card,portrait,name,thumb,*_,row) in self.party_cards.items():
                active,selected=cid==self.model.active,cid==self.model.selected
                signature=card.signature
                if signature[:2]==(active,selected):continue
                card.signature=(active,selected,*signature[2:])
                tint=self.party_card_tint(active)
                self.paint_party_selection(card,portrait,name,thumb,row,cid,active,selected,tint)
                target=float(selected)
                if target!=card.emphasis_target:
                    card.emphasis_from=card.emphasis
                    card.emphasis_started=time.monotonic()
                    card.emphasis_target=target
                    if self.party_emphasis_job is None:
                        self.party_emphasis_job=self.root.after(self.motion_delay(),self.animate_party_emphasis)
        footer=getattr(self,'footer_text',None)
        if footer is not None and footer.winfo_exists():footer.configure(text=self.party_footer_status())

    def party_footer_status(self):
        db = getattr(self.app.manager, 'db', None)
        fields = []
        members = self.model.party[:4]
        stamp = self.model.party_stamp
        if self.model.complete or self.model.party_manual:
            if len(members) == 1 and stamp:
                fields.append(f'파티 {stamp}')
            elif len(members) > 1:
                names = (footer_character_name(db, cid) for cid in members)
                initials = ''.join('행' if name == '여행자' else name[:1] for name in names)
                party = f'파티 {initials}'
                if self.model.party_manual:
                    party += ' (UI 지정)'
                if stamp:
                    party += f' {stamp}'
                fields.append(party)
        active = self.model.tracked_active
        name = footer_character_name(db, active, full=True) if active else '미확인'
        fields.append(f'온필드 {name}')
        if self.model.pending:
            fields.append(f'대기 {len(self.model.pending)}')
        return ' · '.join(fields)

    def outside_settings(self,event):
        if self.modal or self.popup is None:return
        try:
            if event.widget.winfo_toplevel()==self.popup:return
            # The settings button itself closes rather than immediately reopens.
            if event.widget==getattr(self,'settings_button',None):return
            self.close_settings()
        except (AttributeError,tk.TclError):pass
    def settings_focus_check(self,window):
        if self.modal or self.popup is not window or self.body_hidden:return
        try:
            focused=self.popup.focus_displayof()
            if focused is None or focused.winfo_toplevel()!=self.popup:self.close_settings()
        except tk.TclError:pass
    def close_settings(self):
        self.release_theme_cover()
        w=self.popup;self.popup=None
        if w is not None and w.winfo_exists():w.destroy()
        self.arm_fade()
        try:self.app.save_config()
        except Exception as exc:self.status('설정 저장 실패: '+str(exc))
    def input_help(self,content):
        for title,entries in (
            ('키보드',(
                ('F9','현재 조작 중인 캐릭터의 스킨을 랜덤 변경합니다.'),
                ('F11','현재 파티 캐릭터들의 스킨을 랜덤 변경합니다'),
                ('F10','게임에서 준비된 스킨을 리로드합니다.'),
                ('Alt + R','준비된 스킨을 F10과 같은 방식으로 리로드합니다.'),
                ('Alt + `','팝업을 열고 포커스를 줍니다. 열린 팝업을 닫을 때는 게임에 포커스를 돌려줍니다.'),
                ('Alt + Q / E','팝업이 닫혀 있으면 온필드 패키지의 스킨을 앞뒤로 바꿉니다. Status에서는 창을 전환합니다.'),
                ('`','창 전환과 캐릭터 전환 상태를 바꿉니다. 팝업이 닫혀 있으면 다시 엽니다.'),
                ('방향키','Party는 좌우로 캐릭터, 상하로 스킨을 고릅니다. Collection은 반대입니다.'),
            )),
            ('마우스',(
                ('Party 카드에 마우스 올리기','카드의 캐릭터를 바로 선택합니다.'),
                ('한 번 클릭','카드·스킨을 선택하거나 버튼에 표시된 변경을 준비합니다.'),
                ('두 번 클릭','같은 스킨이나 적용 동작을 다시 누르면 리로드합니다.'),
                ('Party 카드 본문 두 번 클릭','미리보기와 버튼 바깥을 누르면 해당 캐릭터의 일반 Collection을 엽니다.'),
                ('파티 전용 Collection 캐릭터 두 번 클릭','미리보기 바깥의 캐릭터 영역을 누르면 해당 캐릭터의 일반 Collection을 엽니다.'),
                ('휠','Party 미리보기와 Collection의 스킨 목록에서 스킨을 넘깁니다. 일반 Collection의 아이콘 보기에서는 캐릭터를 이동합니다.'),
                ('게임에서 휠','팝업이 닫혀 있어도 로드된 온필드 패키지 스킨을 넘깁니다.'),
                ('팝업이 열린 상태에서 휠','파티 전용 Collection에서는 캐릭터를 넘깁니다. 온필드 패키지가 없으면 Party와 목록 보기에서는 스킨을, 아이콘 보기에서는 캐릭터를 넘깁니다.'),
                ('이미지 편집 휠','미리보기의 크롭 크기를 조정합니다.'),
                ('좌우 드래그','파티 전용 Collection의 아치를 돌립니다. 손을 떼면 선택한 스킨을 준비합니다.'),
                ('카드 드래그','Party에 보이는 카드 순서를 수동으로 정렬합니다.'),
                ('오른쪽 클릭','Collection 목록 보기의 미리보기에서 스킨 파일을 관리합니다. 다른 미리보기에서는 현재 적용 스킨을 확인하고, Collection 여백에서는 캐릭터 지정 메뉴를 엽니다.'),
            )),
            ('아이콘',(
                ('★ / ☆','최우선 스킨으로 지정하거나 불러옵니다. 캐릭터마다 하나만 지정할 수 있습니다.'),
                ('✎','출력할 미리보기를 조정합니다.'),
                ('🐞︎','제외한 스킨만 표시해 고장 난 스킨을 확인하고 고칠 수 있게 합니다.'),
                ('⊘','스킨을 변경 후보에서 제외하거나 제외를 해제합니다.'),
                ('⌘','RSM 스킨 패키지를 켜거나 이전 스킨으로 되돌립니다.'),
                ('ALL','마우스를 올리면 파티 전체의 스킨 변경과 디버그 메뉴가 열립니다. ⌘는 파티 패키지를 한 번에 켜거나 끕니다.'),
                ('파티 편성','마우스를 올리면 파티 편성 보관·불러오기·갱신 메뉴가 열립니다.'),
                ('⬚','팝업에 보이는 파티 편성을 보관합니다.'),
                ('▣','보관한 파티 편성을 팝업에 다시 불러옵니다.'),
                ('⭳','마지막으로 확인한 필드 파티를 불러옵니다. 필드 기록이 없으면 마지막 팝업 편성을 불러옵니다.'),
                ('↻','게임 HUD에서 현재 파티 편성을 갱신합니다.'),
                ('📖','ALL에서 다음에 열 Collection을 고릅니다. 파티 전용 보기에서 일반 보기로 전환하면 지금 선택한 캐릭터를 엽니다.'),
            ))
        ):
            header=self.label(content,title,anchor='w',font=('Segoe UI',12,'bold'))
            header.pack(fill='x',padx=self.px(6),pady=(self.px(8),self.px(4)))
            for control,description in entries:
                row=tk.Frame(content,bg=self.c['panel'])
                row.pack(fill='x',padx=self.px(6),pady=(0,self.px(5)))
                row.grid_columnconfigure(0,minsize=self.px(128))
                row.grid_columnconfigure(1,weight=1)
                key=self.label(row,control,anchor='w',justify='left',fg=self.c['accent'],
                               wraplength=self.px(121),font=('Segoe UI',10,'bold'))
                desc=self.label(row,description,anchor='w',justify='left',
                                wraplength=self.px(166),font=('Segoe UI',10))
                key.grid(row=0,column=0,sticky='nw')
                desc.grid(row=0,column=1,sticky='nw')

    def open_settings(self):
        if self.app.busy:return
        if self.popup:self.close_settings();return
        self.close_all_menu();self.activity();self.set_alpha(self.effective_alpha())
        self.stop_window_motion(finish=True)
        w=tk.Toplevel(self.win);self.popup=w
        w.withdraw()
        w.overrideredirect(True);w.attributes('-topmost',True);w.configure(bg=self.c['panel'])
        def close():self.close_settings()
        header=tk.Frame(w,bg=self.c['bg'])
        header.pack(fill='x',ipady=self.px(4))
        header.grid_columnconfigure(1,weight=1)
        back=self.button(header,' ',lambda:page(),width=2,state='disabled',bg=self.c['bg'])
        back.grid(row=0,column=0,padx=5)
        title=self.label(header,'설정',bg=self.c['bg'],font=('Segoe UI',12,'bold'),anchor='w')
        title.grid(row=0,column=1,sticky='ew',padx=8)
        close_button=self.button(header,'✕',close,width=2)
        close_button.grid(row=0,column=2,padx=5)
        header.grid_rowconfigure(0,minsize=max(back.winfo_reqheight(),close_button.winfo_reqheight()))
        viewport=tk.Frame(w,bg=self.c['panel'])
        viewport.pack(fill='both',expand=True)
        left,top,right,bottom=self.rect
        pw=min(right-left,self.px(346))
        ph=min(bottom-top,self.px(420))
        main_width,_,main_x,main_y=self.win._rsm_geometry
        x=max(left,min(right-pw,main_x+main_width-pw))
        y=max(top,min(bottom-ph,main_y+self.px(34)))
        self.place_window(w,pw,ph,x,y)
        w.update_idletasks()
        content_height=max(1,ph-header.winfo_reqheight()-2*self.px(4))
        active_scene=None
        def page(section=None):
            nonlocal active_scene
            # The popup and titlebar keep their geometry on every page.
            scene=tk.Frame(viewport,bg=self.c['panel'])
            scroll=tk.Canvas(scene,bg=self.c['panel'],highlightthickness=0)
            scroll.pack(side='left',fill='both',expand=True)
            scroll.auto_bar=AutoScroll(scene,scroll,self.c,self.px(7))
            body=tk.Frame(scroll,bg=self.c['panel'],padx=self.px(9),pady=self.px(8))
            item=scroll.create_window(0,0,window=body,anchor='nw')
            scroll.bind('<Configure>',lambda e:sync_region(scroll,body,item,True))
            body.bind('<Configure>',lambda e:sync_region(scroll,body,item))
            def text(msg,parent=body):
                self.label(parent,msg,wraplength=self.px(250),justify='left',anchor='w',
                           pady=self.px(3),font=('Segoe UI',11)).pack(fill='x')
            def btn(msg,fn,parent=body,**kw):
                control=self.button(parent,msg,fn,anchor='w',**kw)
                control.pack(fill='x',pady=self.px(2))
                return control
            def group(title,description=None):
                card=tk.Frame(body,bg=self.c['panel'],highlightbackground=self.c['tile'],highlightthickness=1)
                card.pack(fill='x',pady=(0,self.px(7)))
                content=tk.Frame(card,bg=self.c['panel'])
                content.pack(fill='x',padx=self.px(8),pady=self.px(6))
                self.label(content,title,anchor='w',font=('Segoe UI',11,'bold')).pack(fill='x')
                if description:text(description,content)
                return content
            if section is None:
                for label,icon in [('화면','◐'),('입력','⌨'),('여행자 설정','◇'),('트래킹 경로','▣'),('고급 설정','⛭'),('RSM 통합 스킨','⌘'),('프로그램 종료','⏻')]:btn(icon+'  '+label+'  ›',lambda a=label:page(a),fg=self.c['ban'] if label=='프로그램 종료' else self.c['text'])
            elif section=='화면':
                appearance=group('테마와 불투명도')
                btn('현재 테마 · '+('다크' if self.theme=='dark' else '라이트'),
                    lambda:self.toggle_theme(lambda:page(section)),appearance)
                def opacity(value):
                    self.alpha=float(value)
                    self.set_alpha(self.effective_alpha())
                    self.app.config['overlay_alpha']=self.alpha
                slider=tk.Scale(appearance,label='불투명도',from_=.35,to=1.,resolution=.01,
                                orient='horizontal',showvalue=True,bg=self.c['panel'],fg=self.c['text'],
                                highlightthickness=0,troughcolor=self.c['tile'],command=opacity,
                                font=self.font())
                slider.set(self.alpha)
                slider.pack(fill='x')
                transition=group('창 전환 애니메이션')
                animation_enabled=tk.BooleanVar(master=w,value=self.window_animation)
                checklabel=tk.StringVar(master=w)
                def update_check_label():
                    mark='☑' if animation_enabled.get() else '☐'
                    checklabel.set(mark+'  Status·Party·Collection 전환에 사용')
                def save_transition():
                    try:self.set_window_animation(animation_enabled.get())
                    except OSError as exc:
                        animation_enabled.set(self.window_animation)
                        self.status('설정 저장 실패: '+str(exc))
                    update_check_label()
                update_check_label()
                tk.Checkbutton(transition,textvariable=checklabel,variable=animation_enabled,command=save_transition,
                               indicatoron=False,relief='flat',offrelief='flat',bd=0,highlightthickness=0,
                               bg=self.c['panel'],fg=self.c['text'],selectcolor=self.c['panel'],
                               activebackground=self.c['panel'],activeforeground=self.c['text'],
                               font=self.font(),anchor='w').pack(fill='x',pady=(self.px(4),0))
                hide_status=tk.BooleanVar(master=w,value=self.app.config.get('overlay_hide_status_hotkeys',False))
                def save_hide_status():
                    previous=self.app.config.get('overlay_hide_status_hotkeys',False)
                    self.app.config['overlay_hide_status_hotkeys']=hide_status.get()
                    try:self.app.save_config()
                    except OSError as exc:
                        self.app.config['overlay_hide_status_hotkeys']=previous
                        hide_status.set(previous)
                        self.status('설정 저장 실패 · '+str(exc))
                tk.Checkbutton(transition,text='Status 창 끄기',variable=hide_status,command=save_hide_status,
                               bg=self.c['panel'],fg=self.c['text'],selectcolor=self.c['tile'],
                               activebackground=self.c['panel'],activeforeground=self.c['text'],
                               font=self.font(),anchor='w').pack(fill='x',pady=(self.px(4),0))
                text('F9, F11, Alt+R로 닫힌 Status 창을 열지 않습니다.',transition)
                motion=group('모션 프레임 (FPS)','창 전환과 스크롤에 적용합니다. 기존 간격은 약 67 FPS입니다.')
                rates=tk.Frame(motion,bg=self.c['panel'])
                rates.pack(fill='x',pady=(self.px(4),0))
                rate_buttons={}
                def save_motion_rate(rate):
                    self.motion_fps=rate
                    self.app.config['overlay_motion_fps']=self.motion_fps
                    self.app.save_config()
                    for value,button in rate_buttons.items():
                        button.configure(bg=self.c['accent'] if value==rate else self.c['tile'],
                                         fg=self.c['bg'] if value==rate else self.c['text'])
                for column,rate in enumerate(MOTION_RATES):
                    selected=rate==self.motion_fps
                    rates.grid_columnconfigure(column,weight=1,uniform='fps')
                    button=self.button(rates,str(rate) if rate else '기존',lambda value=rate:save_motion_rate(value),
                                       padx=self.px(3),bg=self.c['accent'] if selected else self.c['tile'],
                                       fg=self.c['bg'] if selected else self.c['text'])
                    button.grid(row=0,column=column,sticky='ew',padx=1)
                    rate_buttons[rate]=button
                display=group('창 표시 방식')
                modes=tk.Frame(display,bg=self.c['panel'])
                modes.pack(fill='x',pady=self.px(4))
                buttons={}
                def set_mode(mode):
                    self.set_display_mode(mode)
                    for value,button in buttons.items():
                        active=value==mode
                        button.configure(bg=self.c['accent'] if active else self.c['tile'],
                                         fg=self.c['bg'] if active else self.c['text'])
                for column,(mode,label) in enumerate((('pin','고정'),('fade','페이드아웃'),('hide','숨김'))):
                    modes.grid_columnconfigure(column,weight=1,uniform='modes')
                    selected=self.display_mode==mode
                    button=buttons[mode]=self.button(modes,DISPLAY_MODE_ICONS[mode]+' '+label,
                                lambda m=mode:set_mode(m),padx=self.px(4),
                                bg=self.c['accent'] if selected else self.c['tile'],
                                fg=self.c['bg'] if selected else self.c['text'])
                    button.grid(row=0,column=column,sticky='ew',padx=1)
                delay=group('숨김 대기 시간','페이드아웃 또는 숨김을 선택했을 때 적용합니다. 숨김은 제목바를 남깁니다.')
                seconds=tk.IntVar(value=self.fade_seconds)
                row=tk.Frame(delay,bg=self.c['panel'])
                row.pack(fill='x',pady=(self.px(5),0))
                tk.Spinbox(row,from_=1,to=120,textvariable=seconds,width=5,font=self.font()).pack(side='left')
                self.label(row,'초',font=('Segoe UI',10)).pack(side='left',padx=self.px(5))
                def save_seconds():
                    try:
                        value=int(seconds.get())
                        if not 1<=value<=120:raise ValueError
                        self.fade_seconds=value
                        self.app.config['overlay_fade_seconds']=value
                        self.app.save_config()
                        self.activity()
                        feedback.configure(text='대기 시간 저장됨')
                    except (ValueError,tk.TclError):feedback.configure(text='1~120초를 입력하세요.')
                self.button(row,'저장',save_seconds).pack(side='right')
                feedback=self.label(delay,'',anchor='w',fg=self.c['muted'],font=('Segoe UI',10))
                feedback.pack(fill='x')
            elif section=='입력':
                self.input_help(body)
            elif section=='여행자 설정':
                current,old_name=self.app.traveler_setting()
                variant=tk.StringVar(value=current)
                name=tk.StringVar(value=old_name)
                for value,label in TRAVELER_LABELS.items():
                    tk.Radiobutton(body,text=label,value=value,variable=variant,bg=self.c['panel'],
                        fg=self.c['text'],selectcolor=self.c['tile'],activebackground=self.c['panel'],
                        anchor='w',font=self.font()).pack(fill='x')
                text('게임 HUD에 닉네임이 뜨면 같은 이름을 입력하세요.')
                ttk.Entry(body,textvariable=name).pack(fill='x',pady=self.px(4))
                feedback=self.label(body,'',anchor='w',fg=self.c['ban'],wraplength=self.px(250))
                feedback.pack(fill='x')
                def save_traveler():
                    try:self.app.set_traveler_setting(variant.get(),name.get())
                    except (OSError,ValueError) as exc:feedback.configure(text=str(exc));return
                    page()
                btn('저장',save_traveler)
            elif section=='트래킹 경로':
                text(self.app.mods_path.get() or 'Mods 폴더 미설정')
                def browse():
                    self.modal=True;self.cancel_fade()
                    try:path=filedialog.askdirectory(parent=w,title='Mods 폴더 선택')
                    finally:self.modal=False;self.activity()
                    if path:self.app.mods_path.set(path);self.app.refresh();page(section)
                btn('폴더 선택',browse);btn('새로고침',lambda:(self.app.refresh(),page(section)))
            elif section=='고급 설정':
                timer=group('스킨 타이머','설정한 시간마다 선택한 범위의 스킨을 자동으로 변경합니다.')
                timer_enabled=tk.BooleanVar(master=w,value=bool(self.app.config.get('global_random_enabled',False)))
                timer_min=timer_minimum(self.app.config)
                timer_interval=tk.StringVar(master=w,value=str(self.app.random_timer_seconds()))
                timer_scope=tk.StringVar(master=w,value=self.app.random_timer_scope())
                timer_quiet=tk.BooleanVar(master=w,value=bool(self.app.config.get('global_random_quiet',False)))
                row=tk.Frame(timer,bg=self.c['panel'])
                row.pack(fill='x',pady=self.px(4))
                tk.Checkbutton(row,text='사용',variable=timer_enabled,bg=self.c['panel'],fg=self.c['text'],
                               selectcolor=self.c['tile'],activebackground=self.c['panel'],font=self.font()).pack(side='left')
                tk.Spinbox(row,from_=timer_min,to=600,textvariable=timer_interval,width=5,font=self.font()).pack(side='left',padx=self.px(5))
                self.label(row,'초',font=('Segoe UI',10)).pack(side='left')
                def save_timer():
                    try:
                        value=int(timer_interval.get())
                        if not timer_min<=value<=600:raise ValueError
                        use_timer=timer_enabled.get()
                        self.app.configure_random_timer(use_timer,value,timer_scope.get(),quiet=timer_quiet.get())
                        feedback.configure(text=f'타이머 켜짐 · {value}초 후부터 적용' if use_timer else '타이머 꺼짐')
                    except (ValueError,tk.TclError):feedback.configure(text=f'{timer_min}~600초를 입력하세요.')
                    except OSError as exc:feedback.configure(text=f'타이머 설정 저장 실패 · {exc}')
                self.button(row,'저장',save_timer).pack(side='right')
                scope_row=tk.Frame(timer,bg=self.c['panel'])
                scope_row.pack(fill='x',pady=(0,self.px(4)))
                self.label(scope_row,'변경 범위',font=('Segoe UI',10)).pack(side='left',padx=(0,self.px(4)))
                for timer_mode,label in TIMER_SCOPES.items():
                    tk.Radiobutton(scope_row,text=label,value=timer_mode,variable=timer_scope,padx=self.px(2),
                                   bg=self.c['panel'],fg=self.c['text'],selectcolor=self.c['tile'],
                                   activebackground=self.c['panel'],activeforeground=self.c['text'],
                                   font=self.font(10)).pack(side='left')
                tk.Checkbutton(timer,text='상태 메시지 끄기',variable=timer_quiet,
                               bg=self.c['panel'],fg=self.c['text'],selectcolor=self.c['tile'],
                               activebackground=self.c['panel'],activeforeground=self.c['text'],
                               font=self.font()).pack(anchor='w')
                feedback=self.label(timer,'',anchor='w',fg=self.c['muted'],font=('Segoe UI',10))
                feedback.pack(fill='x')
                operations=group('전체 컬렉션 작업','등록된 모든 캐릭터에 적용합니다.')
                for label,mode in (('현재 스킨을 최우선으로 등록','mark'),('최우선 스킨으로 변경','preferred'),
                                   ('랜덤 스킨으로 변경','random'),('기본 스킨으로 변경','default')):
                    def execute(m=mode,l=label):
                        self.modal=True
                        self.cancel_fade()
                        try:ok=messagebox.askyesno('전체 컬렉션 작업','모든 등록 캐릭터에 '+l+' 작업을 실행할까요?',parent=w)
                        finally:self.modal=False;self.activity()
                        if ok:self.app.overlay_global(m)
                    btn(label,execute,operations)
                scope_group=group('스킨 적용 범위','범위 밖에서는 게임에 기본 스킨이 적용됩니다. Collection에서 고른 스킨은 저장됩니다.')
                scope=getattr(self.app.manager,'scope',None)
                scope_value=tk.StringVar(master=w,value=scope.mode if scope is not None else 'all')
                keep_traveler=tk.BooleanVar(master=w,value=getattr(scope,'keep_traveler',False))
                scope_feedback=self.label(scope_group,'',anchor='w',justify='left',wraplength=self.px(238),
                                          fg=self.c['muted'],font=('Segoe UI',10))
                def finish_scope(mode,message):
                    if scope_feedback.winfo_exists():
                        scope_value.set(mode)
                        keep_traveler.set(getattr(getattr(self.app.manager,'scope',None),'keep_traveler',False))
                        scope_feedback.configure(text=message)
                def change_scope(**options):
                    current=getattr(self.app.manager,'scope',None)
                    current_mode=current.mode if current is not None else 'all'
                    mode=current_mode if options else scope_value.get()
                    try:self.app.set_skin_scope(mode,finish_scope,**options)
                    except (ValueError,OSError,RuntimeError) as exc:
                        finish_scope(current_mode,str(exc))
                for mode,label in SCOPE_LABELS.items():
                    tk.Radiobutton(scope_group,text=label,value=mode,variable=scope_value,command=change_scope,
                                   bg=self.c['panel'],fg=self.c['text'],selectcolor=self.c['tile'],
                                   activebackground=self.c['panel'],activeforeground=self.c['text'],
                                   font=self.font(),anchor='w').pack(fill='x')
                text('온 필드 범위의 F11은 마지막으로 확인한 온필드 스킨을 랜덤 변경합니다.',scope_group)
                tk.Checkbutton(scope_group,text='여행자 스킨 항상 적용',variable=keep_traveler,
                               command=lambda:change_scope(keep_traveler=keep_traveler.get()),
                               bg=self.c['panel'],fg=self.c['text'],selectcolor=self.c['tile'],
                               activebackground=self.c['panel'],activeforeground=self.c['text'],
                               font=self.font(),anchor='w').pack(fill='x')
                text('온필드나 파티 밖에서도 루미네와 아이테르의 스킨 선택을 적용합니다.',scope_group)
                scope_feedback.pack(fill='x')
                hud=group('HUD 변경 시간','숫자키 입력 후 온필드 번호판을 처음 확인할 때까지 기다리는 시간입니다.')
                hud_row=tk.Frame(hud,bg=self.c['panel'])
                hud_row.pack(fill='x',pady=self.px(4))
                hud_delay=tk.StringVar(master=w,value=f'{hud_change_delay_ms(self.app.config)/1000:.2f}')
                tk.Spinbox(hud_row,from_=HUD_CHANGE_DELAY_MIN_MS/1000,to=HUD_CHANGE_DELAY_MAX_MS/1000,
                           increment=HUD_CHANGE_DELAY_STEP_MS/1000,format='%0.2f',textvariable=hud_delay,
                           width=5,font=self.font()).pack(side='left',padx=self.px(5))
                self.label(hud_row,'초',font=('Segoe UI',10)).pack(side='left')
                hud_feedback=self.label(hud,'',anchor='w',fg=self.c['muted'],font=('Segoe UI',10),
                                        justify='left',wraplength=self.px(238))
                hud_feedback.pack(side='bottom',fill='x')
                def save_hud_delay():
                    try:
                        value=parse_hud_change_delay(hud_delay.get())
                    except ValueError as exc:
                        hud_feedback.configure(text=str(exc))
                        return
                    previous=hud_change_delay_ms(self.app.config)
                    self.app.config['hud_change_delay_ms']=value
                    try:self.app.save_config()
                    except (OSError,ValueError) as exc:
                        self.app.config['hud_change_delay_ms']=previous
                        hud_feedback.configure(text=f'HUD 변경 시간 저장 실패 · {exc}')
                        return
                    hud_delay.set(f'{value/1000:.2f}')
                    hud_feedback.configure(text='저장됨')
                self.button(hud_row,'저장',save_hud_delay).pack(side='right')
                if self.model.debug_skins:
                    debug=group('디버그')
                    btn('디버그 모두 종료',lambda:(close(),self.app.overlay_party_action(
                        list(self.model.debug_skins),'debug_off')),debug)
            elif section=='RSM 통합 스킨':
                packages=group('스킨 패키지')
                package_only=tk.BooleanVar(master=w,value=self.app.config.get('package_only',False))
                feedback=self.label(packages,'',anchor='w',wraplength=self.px(245),fg=self.c['muted'])
                def finish_package_only(message):
                    if not feedback.winfo_exists():return
                    package_only.set(self.app.config.get('package_only',False))
                    package_only_button.configure(state='normal')
                    feedback.configure(text=message)
                def change_package_only():
                    try:
                        feedback.configure(text='스킨 패키지 확인 중…')
                        self.app.set_package_only(package_only.get(),done=finish_package_only)
                        if self.app.busy:package_only_button.configure(state='disabled')
                    except (OSError,ValueError) as exc:
                        finish_package_only(str(exc))
                package_only_button=tk.Checkbutton(packages,text='스킨 패키지 한정 변경',variable=package_only,command=change_package_only,
                               bg=self.c['panel'],fg=self.c['text'],selectcolor=self.c['tile'],
                               activebackground=self.c['panel'],activeforeground=self.c['text'],
                               font=self.font(),anchor='w')
                package_only_button.pack(fill='x')
                text('켜면 설치된 패키지를 적용합니다. 일반 스킨도 준비할 수 있으며 직접 리로드할 때 반영됩니다.',packages)
                feedback.pack(fill='x')
                btn('모든 캐릭터 스킨 패키지 제작',lambda:self.package_job_dialog('build'),packages)
                btn('모든 캐릭터 스킨 패키지 삭제',self.confirm_delete_packages,packages,fg=self.c['ban'])
            elif section=='프로그램 종료':
                text('프로그램과 등록된 단축키를 종료합니다.');btn('종료',self.app.close,fg=self.c['ban'])
            def bind_settings_scroll(widget):
                if not isinstance(widget,(tk.Spinbox,tk.Scale)):
                    self.bind_wheel(widget,lambda steps:wheel_view(scroll,-120*steps))
                for child in widget.winfo_children():bind_settings_scroll(child)
            bind_settings_scroll(scroll)
            self.bind_wheel(scroll.auto_bar,lambda steps:wheel_view(scroll,-120*steps))
            scene.place(x=pw,y=0,width=pw,height=content_height)
            w.update_idletasks()
            old,active_scene=active_scene,scene
            w.configure(bg=self.c['panel'])
            header.configure(bg=self.c['bg'])
            title.configure(text=section or '설정',bg=self.c['bg'],fg=self.c['text'])
            for button in (back,close_button):
                header_button_enabled=button is close_button or section is not None
                button.configure(bg=self.c['tile'] if header_button_enabled else self.c['bg'],fg=self.c['text'],
                                 activebackground=self.c['accent'],activeforeground=self.c['bg'])
            back.configure(text='❮' if section else ' ',state='normal' if section else 'disabled')
            viewport.configure(bg=self.c['panel'])
            scene.place_configure(x=0)
            scene.lift()
            if old is not None:
                if w.focus_displayof() is not None:w.focus_set()
                self.root.after_idle(lambda:old.destroy() if old.winfo_exists() else None)
        def tag_tree(widget):
            tags=widget.bindtags()
            if 'RSMOutsideSettings' not in tags:widget.bindtags(('RSMOutsideSettings',)+tags)
            for child in widget.winfo_children():
                if child!=w:tag_tree(child)
        tag_tree(self.win)
        page()
        w.update_idletasks()
        w.deiconify()
        w.focus_set()
        w.bind('<FocusOut>',lambda e:self.root.after(30,lambda:self.settings_focus_check(w)))
        w.bind('<Escape>',lambda e:close())
        w.protocol('WM_DELETE_WINDOW',close)
    def close_all_menu(self):
        menu=self.all_menu
        self.all_menu=None
        self.all_menu_anchor=None
        if menu is not None and menu.winfo_exists():menu.destroy()

    def poll_all_menu(self):
        if self.all_menu is None:return
        if self.stage!=1 or self.body_hidden or self.capture_hidden or self.popup:
            self.close_all_menu()
            return
        x,y=self.win.winfo_pointerxy()
        def inside(widget):
            return (widget is not None and widget.winfo_exists()
                    and widget.winfo_rootx()-4<=x<=widget.winfo_rootx()+widget.winfo_width()+4
                    and widget.winfo_rooty()-4<=y<=widget.winfo_rooty()+widget.winfo_height()+4)
        if not inside(self.all_menu) and not inside(self.all_menu_anchor):
            self.close_all_menu()

    def make_party_menu(self,anchor):
        if self.stage!=1 or self.body_hidden or self.capture_hidden or self.popup or self.app.busy or not self.sync_pointer():
            return None
        if self.all_menu_anchor is anchor:
            return None
        self.close_all_menu()
        self.all_menu_anchor=anchor
        menu=self.all_menu=tk.Toplevel(self.win)
        menu.withdraw()
        menu.overrideredirect(True)
        menu.attributes('-topmost',True)
        menu.configure(bg=self.c['bg'])
        return menu

    def show_party_menu(self,menu,anchor):
        menu.update_idletasks()
        width,height=menu.winfo_reqwidth(),menu.winfo_reqheight()
        left,top,right,bottom=self.rect
        x=max(left,min(right-width,anchor.winfo_rootx()+anchor.winfo_width()-width))
        y=anchor.winfo_rooty()-height+1
        if y<top:y=min(bottom-height,anchor.winfo_rooty()+anchor.winfo_height()-1)
        self.place_window(menu,width,height,x,max(top,y))
        self.show_window(menu)
        self.activity()

    def menu_icon(self,menu,symbol,action):
        side=max(13,self.px(17))
        cell=tk.Frame(menu,width=side,height=side,bg=self.c['bg'])
        cell.pack(side='left',padx=self.px(1),pady=self.px(1))
        cell.pack_propagate(False)
        button=self.button(cell,symbol,action,padx=0,pady=0,font=('Segoe UI Symbol',10))
        button.pack(fill='both',expand=True)
        return button

    def open_party_composition(self):
        anchor=self.party_form_button
        menu=self.make_party_menu(anchor)
        if menu is None:return
        def toggle_stash():
            self.app.toggle_party_stash()
            if self.all_menu is menu:
                stash.configure(text='▣' if self.app.party_stash_ready() else '⬚')
        def invoke(action):
            self.close_all_menu()
            action()
        stash=self.menu_icon(menu,'▣' if self.app.party_stash_ready() else '⬚',toggle_stash)
        self.menu_icon(menu,'⭳',lambda:invoke(self.app.restore_last_field_party))
        self.menu_icon(menu,'↻',lambda:invoke(self.app.request_party_sync))
        self.show_party_menu(menu,anchor)

    def open_all_menu(self):
        if not self.model.party:return
        w=self.make_party_menu(self.all_button)
        if w is None:return
        ids=tuple(self.model.party)
        for symbol,action in [('⚅','random'),('★','preferred'),('🌱','default'),('⌘','package'),('📖','party_view'),('🐞','debug')]:
            b=self.menu_icon(w,symbol,lambda:None)
            if action=='party_view':
                def toggle(button=b):
                    if self.stage!=1 or not self.app.overlay_allowed():return
                    self.party_collection_enabled=not self.party_collection_enabled
                    button.configure(**self.party_view_colors(self.party_collection_enabled))
                    if self.party_collection_enabled:
                        self.prepare_icon_entry(True,self.model.selected,'')
                b.configure(command=toggle,**self.party_view_colors(self.party_collection_enabled))
            elif action=='package':
                eligible=[cid for cid in ids if self.known(cid) and any(
                    name not in self.collection_info(cid)['excluded_skins'] for name in pack_names(self.collection_info(cid)))
                    and cid not in self.model.debug_skins]
                active=bool(eligible) and all(self.party_pack_selected(cid,self.skin(cid)) for cid in eligible)
                def toggle_packages():
                    self.close_all_menu()
                    self.app.toggle_party_packs(ids)
                b.configure(command=toggle_packages,state='normal' if eligible else 'disabled',**self.party_view_colors(active))
            elif action=='debug':self.action_clicks.bind(b,('all','debug'),lambda:self.app.overlay_debug(ids),self.app.overlay_reload)
            else:self.action_clicks.bind(b,('all',action),lambda a=action:self.app.overlay_party_action(ids,a),self.app.overlay_reload)
        self.show_party_menu(w,self.all_button)

    def known(self,cid):return bool(self.app.manager and cid in self.app.manager.db.data['characters'])
    def collection_info(self,cid):
        if self.known(cid):return self.app.manager.db.data['characters'][cid]
        return EMPTY_COLLECTION_ENTRY if cid in TRAVELER_NAMES else None
    def skin(self,cid):
        if self.pending_icon_skin is not None and self.pending_icon_skin[0]==cid:
            return self.pending_icon_skin[1]
        motion=self.list_skin_motion
        if motion is not None and motion[0]==cid:return motion[1][motion[2]]
        if self.applied_preview is not None and self.applied_preview[0]==cid:return self.applied_preview[1]
        if not self.known(cid):return None
        if cid not in self.skin_snapshot:
            try:self.skin_snapshot[cid]=current_skin(self.app.manager,cid)
            except Exception:self.skin_snapshot[cid]=None
        return self.skin_snapshot[cid]
    def portrait_path(self,cid):
        if cid in self.portraits:return self.portraits[cid]
        if self.portrait_index is None:
            self.portrait_index=portrait_index(user_file('character_portraits'))
        db=self.app.manager.db if self.app.manager else None
        name=ko_name(db,cid)
        path=portrait_asset(self.portrait_index,cid,name,getattr(db,'names',{}))
        self.portraits[cid]=path
        return path

    def preview_asset(self,cid,skin,kind):
        if kind=='portrait':
            return self.portrait_path(cid),None
        if is_pack_name(skin):return RESOURCE_ROOT/PACK_PREVIEW_FILE,None
        return self.cached_preview(cid,skin),self.store.get(cid,skin,'square' if kind=='icon' else kind)

    def preview_pixels(self,path,kind,box,stamp):
        # An enable/disable rename does not change the pixels or their crop.
        folder=path.parent
        source_path=folder.with_name(original_name(folder))/path.name if kind!='portrait' else path
        disk_key=(str(source_path),stamp.st_mtime_ns,stamp.st_size,kind,str(box))
        scaled=kind in ('portrait','icon','tall')
        if scaled and disk_key in self.icon_sources:return self.icon_sources[disk_key]
        im=self.read_preview(path,kind,box)
        if im is None:return None
        if scaled:
            edge=768 if kind=='tall' else 512
            im.thumbnail((edge,edge),Image.Resampling.LANCZOS)
            self.icon_sources[disk_key]=im
            if len(self.icon_sources)>16:self.icon_sources.pop(next(iter(self.icon_sources)))
        return im

    @staticmethod
    def read_preview(path,kind,box,*,draft_edge=None):
        with Image.open(path) as src:
            if src.format=='JPEG' and kind!='portrait':
                if draft_edge is None:
                    dimension=2048 if box else 1024
                else:
                    fraction=min(box[2]-box[0],box[3]-box[1]) if box and len(box)==4 else 1.
                    dimension=math.ceil(draft_edge/max(.12,fraction))
                src.draft('RGB',(dimension,dimension))
            if src.width*src.height>ICON_DECODE_LIMIT:
                return None
            im=ImageOps.exif_transpose(src).convert('RGBA')
        if kind=='portrait':
            im=ImageOps.flip(im)
            bounds=im.getbbox()
            if bounds:im=im.crop(bounds)
        elif box and len(box)==4 and 0<=box[0]<box[2]<=1 and 0<=box[1]<box[3]<=1:
            im=im.crop(tuple(round(v*(im.width if i%2==0 else im.height)) for i,v in enumerate(box)))
        return im

    @staticmethod
    def preview_size(im,kind,size):
        if kind not in ('portrait','pack'):return ImageOps.fit(im,size,Image.Resampling.LANCZOS)
        im=im.copy()
        im.thumbnail(size,Image.Resampling.LANCZOS)
        canvas=Image.new('RGBA',size)
        canvas.alpha_composite(im,((size[0]-im.width)//2,(size[1]-im.height)//2))
        return canvas

    def preview_photo(self,im,kind,size,angle=0):
        if kind=='icon':
            mask=Image.new('L',size)
            ImageDraw.Draw(mask).rounded_rectangle((0,0,size[0]-1,size[1]-1),radius=max(3,size[0]//7),fill=255)
            im.putalpha(ImageChops.multiply(im.getchannel('A'),mask))
        if angle:im=im.rotate(-angle,resample=Image.Resampling.BICUBIC,expand=True)
        return ImageTk.PhotoImage(im,master=self.win)

    def img(self,cid,skin,kind,size,angle=0):
        try:
            if is_pack_name(skin) and kind!='portrait':
                path=RESOURCE_ROOT/PACK_PREVIEW_FILE
                stamp=path.stat()
                key=('pack',kind,size,stamp.st_mtime_ns,stamp.st_size,angle)
                photo=self.cache.get(key)
                if photo is None:
                    im=self.preview_pixels(path,kind,None,stamp)
                    if im is None:return None
                    photo=self.preview_photo(self.preview_size(im,'pack',size),kind,size,angle)
                    self.cache.put(key,photo)
                return photo
            if self.app.manager is not None and kind in ('icon','portrait'):
                key=self.icon_entry_key(cid,skin)
                if key in self.icon_entry_sources:
                    source=self.icon_entry_sources[key]
                    if source is None:return None
                    version,im=source
                    photo_key=('entry',version,size,angle)
                    photo=self.cache.get(photo_key)
                    if photo is None:
                        photo=self.preview_photo(self.preview_size(im,kind,size),kind,size,angle)
                        self.cache.put(photo_key,photo)
                    return photo
            path,box=self.preview_asset(cid,skin,kind)
            if not path:return None
            st=path.stat();key=(str(self.app.manager.mods_path) if kind!='portrait' else '',cid,skin,kind,size,str(box),st.st_mtime_ns,st.st_size,path.name,angle)
            photo=self.cache.get(key)
            if photo is None:
                im=self.preview_pixels(path,kind,box,st)
                if im is None:return None
                photo=self.preview_photo(self.preview_size(im,kind,size),kind,size,angle)
                self.cache.put(key,photo)
            return photo
        except Exception:return None
    def cached_preview(self,cid,skin):
        if is_pack_name(skin):return RESOURCE_ROOT/PACK_PREVIEW_FILE
        if skin is None or not self.known(cid):return None
        manager=self.app.manager
        folder=manager.preview_folder(cid,skin)
        if folder is None:return None
        key=str(folder.with_name(original_name(folder)))
        stamp=preview_stamp(folder)
        if (cached:=self.preview_paths.get(key)) is not None and cached[0]==stamp:
            self.preview_paths.move_to_end(key)
            if cached[1] is None:return None
            path=checked_path(manager.mods_path,folder/cached[1])
            if path.is_file():return path
        path=find_preview(folder)
        self.preview_paths[key]=(stamp,path.relative_to(folder) if path is not None else None)
        self.preview_paths.move_to_end(key)
        if len(self.preview_paths)>1024:self.preview_paths.popitem(last=False)
        return path
    def select(self,cid):
        if self.app.busy:return
        self.app.manual_select(cid) if self.stage==1 else self.list_select(cid)
    def action(self,cid,action,reload=False,skin=None):
        self.action_clicks.cancel()
        if not self.known(cid) or not self.app.overlay_allowed():return
        before=self.collection_choices(cid,party=True)[0] if self.party_view_return is not None else self.skin(cid)
        self.cancel_collection_wheel()
        self.applied_preview=None
        self.motion=(cid,before,action,skin)
        return self.app.overlay_action(cid,action,skin,reload)
    def navigate(self,action,alt=False):
        self.action_clicks.cancel()
        if self.stage==1 and alt:self.app.manual_cycle(1 if action=='next' else -1);return
        cid=self.model.selected
        if not self.known(cid):return
        if self.stage==2 and self.icon_mode:
            current,skins,_=self.collection_choices(cid,party=self.party_view_return is not None)
            i=skins.index(current);j=max(0,min(len(skins)-1,i+(1 if action=='next' else -1)))
            if i!=j:self.action(cid,'select',False,skins[j])
        else:self.action(cid,action)
    def arrow(self,direction):
        self.action_clicks.cancel()
        if self.stage==1:
            if direction in ('left','right'):self.app.manual_cycle(1 if direction=='right' else -1)
            else:self.navigate('next' if direction=='down' else 'back')
        elif self.stage==2:
            if direction in ('left','right'):self.navigate('next' if direction=='right' else 'back')
            else:self.move_character(1 if direction=='down' else -1)
    def move_character(self,delta,*,animate=True):
        rows=getattr(self,'filtered',())
        if not rows or not self.app.overlay_allowed():return False
        index=rows.index(self.model.selected) if self.model.selected in rows else 0
        target=rows[max(0,min(len(rows)-1,index+delta))]
        if target==self.model.selected:return False
        self.list_select(target,animate=animate)
        return self.model.selected==target
    def party_view_ids(self):
        # Preserve the manually arranged party order, not the collection sort.
        return list(dict.fromkeys(c for c in self.model.party if self.collection_info(c) is not None))[:4]
    def restore_party_view(self):
        mode,selected,query,zoom,scroll=self.party_view_return
        self.party_view_return=None;self.icon_mode=mode;self.icon_zoom=zoom
        self.model.selected=selected;self.search.set(query);self.scroll_value=scroll
        self.scroll_key=selected;self.grid_canvas=None
        self.motion=None;self.row_motion=0;self.drag_offset=0.;self.icon_drag=None

    def enter_party_view(self):
        ids=self.party_view_ids()
        if not ids:return False
        self.remember_scroll()
        self.party_view_return=(self.icon_mode,self.model.selected,self.search.get(),self.icon_zoom,self.scroll_value)
        self.grid_canvas=None
        self.icon_mode=True;self.icon_zoom=False;self.search.set('')
        self.model.selected=self.model.active if self.model.active in ids else ids[0]
        self.motion=None;self.row_motion=0;self.drag_offset=0.
        return True

    def party_view_colors(self,enabled):
        bg=self.c['accent'] if enabled else self.c['tile']
        fg=self.c['bg'] if enabled else self.c['text']
        return dict(bg=bg,fg=fg,activebackground=bg,activeforeground=fg)

    def toggle_party_view(self):
        if self.app.busy or self.stage!=2 or self.capture_hidden or self.body_hidden:return
        if self.popup or (self.editor and self.editor.winfo_exists()):return
        if self.party_view_return is not None:
            self.party_collection_enabled=False
            self.open_character(self.model.selected)
            return
        if self.prepare_icon_entry(True,self.model.selected,'',self.toggle_party_view):return
        self.win.focus_force()
        self.dismiss_toast()
        if self.enter_party_view():self.party_collection_enabled=True
        else:self.status('표시할 파티 캐릭터가 없습니다.');return
        self.render()
        self.activity()

    def open_character(self,cid):
        if self.app.busy:return
        mode=self.party_view_return[0] if self.party_view_return is not None else self.icon_mode
        if mode and self.prepare_icon_entry(False,cid,'',lambda:self.open_character(cid)):return
        self.win.focus_force()
        self.dismiss_toast()
        if self.party_view_return is not None:self.restore_party_view()
        self.model.selected=cid;self.search.set('');self.stage=2;self.render(animate=True);self.activity()

    def party_character_click(self,event,cid):
        if not cid or self.party_view_return is None or not self.app.overlay_allowed() or not self.window_input_ready():
            return 'break'
        previous=self.party_row_click
        if previous is not None:
            old,at,x,y=previous
            tx,ty=ActionClicks.tolerance()
            if (old==cid and (event.time-at)&0xffffffff<=CARD_DOUBLE_CLICK_MS
                    and abs(x-event.x_root)<=tx and abs(y-event.y_root)<=ty):
                self.open_character(cid)
                return 'break'
        self.action_clicks.cancel()
        self.list_select(cid,animate=False)
        self.party_row_click=(cid,event.time,event.x_root,event.y_root)
        return 'break'
    def party_menu(self,e,cid):
        if not self.known(cid) or not self.app.overlay_allowed():return 'break'
        m=tk.Menu(self.win,tearoff=False);m.add_command(label='캐릭터 지정',command=lambda:self.app.manual_assign(cid,None))
        for i in range(4):m.add_command(label=f'파티{i+1} 지정',command=lambda j=i:self.app.manual_assign(cid,j),state='normal' if i<=len(self.model.party) else 'disabled')
        if self.stage==2 and cid in self.app.manager.db.data['characters']:
            m.add_separator()
            m.add_command(label='RSM 스킨 패키지 만들기',command=lambda:self.app.create_fast_switch_pack(cid))
        self.activity()
        try:m.tk_popup(e.x_root,e.y_root)
        finally:m.grab_release()
        return 'break'

    def show_applied_preview(self,cid):
        if not self.app.overlay_allowed():return 'break'
        info=self.collection_info(cid)
        if info is None:return 'break'
        previous=self.skin(cid)
        applied=reloaded_skin(info)
        self.cancel_collection_wheel()
        self.action_clicks.cancel()
        self.applied_preview=(cid,applied)
        self.motion=(cid,previous,'show_applied',applied)
        self.model.selected=cid
        self.refresh_content(invalidate=False)
        if self.stage==2 and not self.icon_mode:self.reveal_grid_skin(applied)
        self.motion=None
        self.activity()
        return 'break'

    def create_package_dialog(self,cid,names):
        if not names:
            self.package_job_dialog('build',cid=cid)
            return
        parent=self.popup or self.win
        self.modal=True
        self.cancel_fade()
        try:
            if len(names)>1:
                options='\n'.join(f'{index}. {name}' for index,name in enumerate(names,1))
                choice=simpledialog.askinteger('덮어쓸 패키지 선택',options,initialvalue=1,
                                               minvalue=1,maxvalue=len(names),parent=parent)
                if choice is None:return
                name=names[choice-1]
            else:name=names[0]
            confirmed=messagebox.askyesno('스킨 패키지 덮어쓰기',f'「{name}」을 새 패키지로 덮어쓸까요?',parent=parent)
        finally:self.modal=False;self.activity()
        if confirmed:self.package_job_dialog('build',cid=cid,overwrite=name)

    def confirm_delete_packages(self):
        self.modal=True
        self.cancel_fade()
        try:
            confirmed=messagebox.askyesno('스킨 패키지 전체 삭제','모든 캐릭터의 스킨 패키지를 삭제할까요?',
                                           parent=self.popup or self.win)
        finally:self.modal=False;self.activity()
        if confirmed:self.package_job_dialog('delete')

    def package_job_dialog(self,action,*,cid=None,overwrite=None):
        if self.app.busy:return
        parent=self.popup or self.win
        title='스킨 패키지 삭제' if action=='delete' else '스킨 패키지 제작'
        window=tk.Toplevel(parent)
        window.title(title)
        window.transient(parent)
        window.attributes('-topmost',True)
        window.configure(bg=self.c['panel'])
        window.resizable(False,False)
        self.cancel_fade()
        self.modal=True
        job=None
        finished=False
        message=self.label(window,'작업 준비 중…',bg=self.c['panel'],anchor='w',justify='left',wraplength=self.px(295),
                           width=38,font=self.font(11))
        message.pack(fill='x',padx=self.px(12),pady=(self.px(12),self.px(5)))
        meter=ttk.Progressbar(window,length=self.px(286),mode='determinate')
        meter.pack(fill='x',padx=self.px(12),pady=self.px(4))
        actions=tk.Frame(window,bg=self.c['panel'])
        actions.pack(fill='x',padx=self.px(12),pady=self.px(8))
        def cancel():
            if finished:
                window.grab_release()
                window.destroy()
                self.modal=False
                self.activity()
            elif job is not None:
                accepted=job()
                cancel_button.configure(state='disabled')
                message.configure(text='취소 요청됨 · 이전 상태로 복구 중…' if accepted else '변경 확정 · 정리 중…')
        cancel_button=self.button(actions,'취소',cancel)
        cancel_button.pack(side='right')
        window.protocol('WM_DELETE_WINDOW',cancel)
        window.bind('<Escape>',lambda _:cancel())
        def progress(done,total,phase):
            if not window.winfo_exists():return
            meter.configure(maximum=max(1,total),value=done)
            if cancel_button.cget('state')=='normal':
                message.configure(text=f'{done} / {total}\n{phase}')
            if phase=='변경 확정 · 정리 중':cancel_button.configure(state='disabled')
        def done(result,detail):
            nonlocal finished
            finished=True
            if not window.winfo_exists():
                self.modal=False
                return
            message.configure(text=result)
            cancel_button.configure(text='닫기',state='normal')
            if detail:
                self.button(actions,'호환성 상세',lambda:messagebox.showinfo(title,detail,parent=window)).pack(side='left')
        try:
            job=self.app.start_pack_job(action,cid=cid,overwrite=overwrite,progress=progress,done=done)
        except (OSError,ValueError,RuntimeError) as exc:done(str(exc),'')
        window.update_idletasks()
        window.grab_set()
        window.focus_set()

    def skin_context_menu(self,event,cid,skin):
        if not self.known(cid) or not self.app.overlay_allowed():return 'break'
        if skin is None:return self.show_applied_preview(cid)
        menu=tk.Menu(self.win,tearoff=False)
        if not is_pack_name(skin):
            menu.add_command(label='이름변경',command=lambda:self.edit_skin_labels(cid,skin,'name'))
        menu.add_command(label='별칭변경',command=lambda:self.edit_skin_labels(cid,skin,'alias'))
        def explore():
            try:
                path=self.app.manager.preview_folder(cid,skin)
                if path is None:raise FileNotFoundError('스킨 폴더를 찾을 수 없습니다.')
                os.startfile(str(path))
            except (AttributeError,OSError,ValueError) as exc:self.app.status.set(f'탐색기 열기 실패 · {exc}')
        def delete():
            self.modal=True
            self.cancel_fade()
            try:confirmed=messagebox.askyesno('스킨 삭제',f'「{skin}」 스킨 폴더를 휴지통으로 보낼까요?',parent=self.win)
            finally:self.modal=False;self.activity()
            if confirmed:self.app.change_skin_file(cid,skin,'delete')
        menu.add_command(label='탐색기 열기',command=explore)
        menu.add_command(label='삭제',command=delete)
        self.action_clicks.cancel()
        self.activity()
        try:menu.tk_popup(event.x_root,event.y_root)
        finally:menu.grab_release()
        return 'break'

    def slide(self,canvas,tag,dx,dy,duration=170):
        if not (dx or dy):return
        canvas.move(tag,dx,dy);start=time.monotonic();last=[dx,dy];epoch=self.draw_epoch
        if hasattr(canvas,'moving_tags'):canvas.moving_tags.add(tag)
        def tick():
            if not canvas.winfo_exists() or epoch!=self.draw_epoch:return
            f=min(1,(time.monotonic()-start)/(duration/1000));remain=(1-f)**3
            now=[dx*remain,dy*remain];canvas.move(tag,now[0]-last[0],now[1]-last[1]);last[:]=now
            if f<1:self.root.after(self.motion_delay(),tick)
            elif hasattr(canvas,'moving_tags'):canvas.moving_tags.discard(tag)
        self.root.after(self.motion_delay(),tick)
    def square_button(self,parent,text,fn,**kw):
        b=self.button(parent,text,fn,font=('Segoe UI Symbol',9),padx=0,pady=0,**kw)
        return b
    def corner(self,b,thumb,corner):
        size=self.px(17);opts={'nw':dict(x=2,y=2),'ne':dict(relx=1,x=-2,y=2,anchor='ne'),'se':dict(relx=1,rely=1,x=-2,y=-2,anchor='se')}[corner]
        b.place(in_=thumb,width=size,height=size,**opts)
    def paint_thumb(self,canvas,cid,skin,size,y,tag):
        x,y=size[0]/2,y+size[1]/2
        tile=canvas.create_rectangle(x,y,x,y,fill=self.c['tile'],outline='',tags=tag)
        image=canvas.create_image(x,y,tags=tag)
        label=canvas.create_text(x,y,text='기본',fill=self.c['muted'],tags=tag)
        layer={'tile':tile,'image':image,'label':label,'skin':skin,'size':None,'photo':None}
        canvas.layers[tag]=layer
        self.resize_thumb_layer(canvas,cid,layer)

    def resize_thumb_layer(self,canvas,cid,layer):
        width,height=canvas.signature[1]
        amount=canvas.emphasis
        size=(max(1,round(width*(.92+.08*amount))),max(1,round(height*(.92+.08*amount))))
        if layer['size']==size:return
        x,y=canvas.coords(layer['image'])
        w,h=size
        canvas.coords(layer['tile'],x-w/2,y-h/2,x+w/2,y+h/2)
        photo=self.img(cid,layer['skin'],'tall',size)
        layer.update(size=size,photo=photo)
        canvas.itemconfigure(layer['image'],image=photo or '',state='normal' if photo else 'hidden')
        canvas.itemconfigure(layer['label'],state='normal' if not photo and layer['skin'] is None else 'hidden')

    def delete_thumb_layer(self,canvas,tag):
        canvas.delete(tag)
        canvas.layers.pop(tag,None)

    def animate_thumb(self,canvas,tags,distance,cleanup,duration=.17):
        canvas.epoch=getattr(canvas,'epoch',0)+1
        epoch=canvas.epoch
        began=time.monotonic()
        last=0.
        def tick():
            nonlocal last
            if not canvas.winfo_exists() or canvas.epoch!=epoch:return
            t=min(1.,(time.monotonic()-began)/duration)
            shifted=distance*(1-(1-t)**3)
            for tag in tags:canvas.move(tag,0,shifted-last)
            last=shifted
            if t<1:self.root.after(self.motion_delay(),tick)
            else:cleanup()
        tick()

    def update_thumb(self,cv,cid,skin,size):
        signature=(skin,size)
        if getattr(cv,'signature',None)==signature:return
        old=getattr(cv,'signature',None);cv.signature=signature
        cv.epoch=getattr(cv,'epoch',0)+1
        cv.configure(width=size[0],height=size[1]);cv.delete('all');cv.layers.clear()
        self.paint_thumb(cv,cid,skin,size,0,'new')
        if old and old[0]!=skin and self.motion and self.motion[0]==cid:
            direction=-1 if self.motion[2]=='back' else 1
            offset=0.
            if getattr(cv,'swipe_transition',None) is not None:
                offset,direction=cv.swipe_transition
                cv.swipe_transition=None
            self.paint_thumb(cv,cid,old[0],size,offset,'old')
            cv.tag_raise('new')
            start_y=direction*size[1]+offset
            cv.move('new',0,start_y)
            self.animate_thumb(cv,('new','old'),-start_y,lambda:self.delete_thumb_layer(cv,'old'))

    def reset_party_swipe(self,cid):
        card=self.party_cards.get(cid)
        if card is None:return
        canvas=card[3]
        transition=getattr(canvas,'swipe_transition',None)
        if transition is not None:
            canvas.swipe_transition=None
            self.animate_thumb(canvas,('new','swipe_preview'),-transition[0],
                               lambda:self.delete_thumb_layer(canvas,'swipe_preview'),.14)

    def bind_party_swipe(self,canvas,cid):
        key=(cid,'preview')
        self.action_clicks.bind(canvas,key,lambda:self.app.overlay_preview_select(cid,False),
                                self.app.overlay_reload,lambda:self.show_applied_preview(cid))

        def press(event):
            if not self.app.overlay_allowed():return 'break'
            if canvas.find_withtag('old') or canvas.find_withtag('swipe_preview'):
                skin,size=canvas.signature
                canvas.signature=None
                self.update_thumb(canvas,cid,skin,size)
            info=self.collection_info(cid) or {}
            package=self.party_pack_selected(cid,self.skin(cid))
            loaded=info.get('overlay_reloaded_skin')
            pack=self.party_pack_preview(cid,loaded) if package and is_pack_name(loaded) else None
            names=pack_member_names(self.app.manager,cid,pack) if pack is not None else (
                () if package else info.get('known_skins',()))
            skins=[skin for skin in names if skin in info.get('known_skins',()) and skin not in info.get('excluded_skins',())
                   and not is_pack_name(skin)]
            canvas.swipe={'x':event.x_root,'y':event.y_root,'offset':0.,'direction':0,'candidate':None,
                          'package':package,'skins':skins}
            return 'break'

        def move(event):
            drag=getattr(canvas,'swipe',None)
            if drag is None or not self.known(cid):return
            dy=event.y_root-drag['y']
            if not drag['direction'] and (abs(dy)<self.px(6) or abs(dy)<=abs(event.x_root-drag['x'])):return
            current,size=canvas.signature
            skins=drag['skins']
            if not skins:return
            direction=1 if dy<0 else -1
            index=skins.index(current) if current in skins else (-1 if direction==1 else 0)
            candidate=skins[(index+direction)%len(skins)]
            if candidate==current:return
            self.action_clicks.cancel()
            offset=max(-size[1],min(size[1],dy))
            delta=offset-drag['offset']
            canvas.move('new',0,delta)
            if drag['direction']!=direction:
                self.delete_thumb_layer(canvas,'swipe_preview')
                self.paint_thumb(canvas,cid,candidate,size,offset+direction*size[1],'swipe_preview')
            else:
                canvas.move('swipe_preview',0,delta)
            drag.update(offset=offset,direction=direction,candidate=candidate)

        def release(event):
            drag=getattr(canvas,'swipe',None)
            if drag is None:return 'break'
            move(event)
            canvas.swipe=None
            if not drag['direction']:
                return self.action_clicks.single((key,1),lambda:self.app.overlay_preview_select(cid,False))
            def clear_preview():
                self.delete_thumb_layer(canvas,'swipe_preview')
            if abs(drag['offset'])>=max(self.px(21),canvas.signature[1][1]*.2):
                canvas.swipe_transition=(drag['offset'],drag['direction'])
                if drag['package']:
                    if self.app.switch_party_pack_from_wheel(cid,drag['direction']):
                        return 'break'
                elif self.action(cid,'select',False,drag['candidate']):
                    canvas.swipe_transition=None
                    clear_preview()
                    return 'break'
                canvas.swipe_transition=None
            self.animate_thumb(canvas,('new','swipe_preview'),-drag['offset'],clear_preview,.14)
            return 'break'

        def double(_event):
            canvas.swipe=None
            return self.action_clicks.double((key,1),self.app.overlay_reload)

        canvas.bind('<ButtonPress-1>',press)
        canvas.bind('<B1-Motion>',move)
        canvas.bind('<ButtonRelease-1>',release)
        canvas.bind('<Double-Button-1>',double)
    def bind_action(self,widget,cid,action,skin=None):
        self.action_clicks.bind(widget,(cid,action,skin),lambda:self.action(cid,action,False,skin),self.app.overlay_reload,lambda:self.show_applied_preview(cid))
    def party_panel(self,parent):
        area=tk.Frame(parent,bg=self.party_bg)
        area.pack(fill='both',expand=True,padx=self.px(5),pady=self.px(3))
        self.party_canvas=tk.Canvas(area,bg=self.party_bg,bd=0,highlightthickness=0,height=self.px(36))
        self.party_canvas.pack(side='left',fill='both',expand=True)
        self.party_scroll=AutoScroll(area,self.party_canvas,self.c,self.px(7))
        body=self.party_body=tk.Frame(self.party_canvas,bg=self.party_bg)
        item=self.party_canvas.create_window(0,0,window=body,anchor='nw')
        canvas=self.party_canvas
        canvas.itemconfigure(item,width=max(1,self.size()[0]-self.px(10)))
        self.bind_wheel(canvas,lambda steps:wheel_view(canvas,-120*steps))
        if not self.model.party:
            self.label(body,'아직 확인된 파티 없음 · F9 / F11',bg=self.c['panel'],fg=self.c['muted'],pady=10,wraplength=self.size()[0]-20).pack();return
        def card_layout(event):
            self.draw_party_card_face(event.widget)
            self.schedule_fit()
        for cid in self.model.party:
            card=tk.Canvas(body,bg=self.party_bg,highlightthickness=0,bd=0)
            card.face=card.create_rectangle(0,0,0,0,fill=self.c['panel'],outline='')
            card.bind('<Configure>',card_layout)
            portrait_box=tk.Frame(card,bg=self.c['panel'])
            portrait_box.pack(pady=(self.px(11),0))
            portrait_box.pack_propagate(False)
            portrait=self.label(portrait_box,'—',bg=self.c['panel'])
            portrait.pack(fill='both',expand=True)
            name=self.label(card,cid,bg=self.c['panel'],justify='center',height=2,pady=self.px(4))
            name.pack(fill='x',padx=self.px(5))
            for part in (card,portrait_box,portrait,name):
                self.bind_card_surface(part,cid,body,canvas)
            thumb=tk.Canvas(card,bg=self.c['tile'],bd=0,highlightthickness=0);thumb.pack()
            thumb.layers={}
            self.bind_party_swipe(thumb,cid)
            self.bind_wheel(thumb,lambda steps,c=cid:self.wheel_skin(c,steps))
            star=self.square_button(card,'☆',lambda:None);ban=self.square_button(card,'⊘',lambda:None);edit=self.square_button(card,'✎',lambda:None)
            row=tk.Frame(card,bg=self.c['panel']);row.pack(pady=(3,self.px(11)))
            self.bind_card_surface(row,cid,body,canvas)
            for symbol,action in [('⚅','random'),('★','preferred'),('🌱','default'),('⌘','pack'),('🐞','debug')]:
                b=self.button(row,symbol,lambda:None,padx=self.px(2),pady=1,font=('Segoe UI Symbol',10));b.pack(side='left',padx=1)
                if action=='debug':
                    self.debug_buttons[cid]=b;self.action_clicks.bind(b,(cid,'debug'),lambda c=cid:self.app.overlay_debug([c]),self.app.overlay_reload)
                elif action=='pack':
                    self.pack_buttons[cid]=b
                    b.configure(command=lambda c=cid:self.app.toggle_party_pack(c))
                else:self.bind_action(b,cid,action)
            self.party_cards[cid]=(card,portrait,name,thumb,star,ban,edit,row)
            self.bind_card_repeat(card,cid)
        self.update_party_cards()
    def update_party_cards(self):
        if not self.model.party:return
        n=len(self.model.party)
        available=self.size()[0]-self.px(17)
        pitch=max(1,min(self.px(150),available//n))
        offset=max(0,(available-n*pitch)//2)
        card_width=min(self.px(142),max(1,pitch-self.px(4)))
        preview_size=(max(1,min(card_width-self.px(10),self.px(126))),self.px(180))
        portrait_size=(self.px(68),self.px(62))
        newpos={}
        retarget=False
        for i,cid in enumerate(self.model.party):
            card,p,name,thumb,star,ban,edit,row=self.party_cards[cid];active=cid==self.model.active;selected=cid==self.model.selected;skin=self.skin(cid)
            tint=self.party_card_tint(active)
            target=float(selected)
            if not hasattr(card,'emphasis'):
                card.emphasis=card.emphasis_target=thumb.emphasis=target
            elif card.emphasis_target!=target:
                card.emphasis_from=card.emphasis
                card.emphasis_started=time.monotonic()
                card.emphasis_target=target
                retarget=True
            x=offset+i*pitch+(pitch-card_width)//2
            newpos[cid]=(x,0)
            info=self.app.manager.db.data['characters'][cid] if self.known(cid) else {}
            pack_ready=bool(pack_names(info))
            pack_selected=pack_ready and self.party_pack_selected(cid,skin)
            if pack_selected:
                loaded=info.get('overlay_reloaded_skin')
                if not is_pack_name(skin):skin=loaded
                if skin==loaded and cid not in self.model.pending:
                    pack=self.party_pack_preview(cid,skin)
                    if pack is not None and info.get('overlay_loaded_pack_digest',pack.digest)==pack.digest:
                        actual=selected_variant(self.app.manager,cid,pack)
                        if actual in info['known_skins']:skin=actual
            sig=(active,selected,skin,preview_size,pack_ready,pack_selected)
            preferred=info.get('preferred_skin')==skin and skin is not None;banned=skin in info.get('excluded_skins',[]);debug=cid in self.model.debug_skins;sig+=(preferred,banned,debug,bool(info.get("excluded_skins")))
            if cid in self.debug_buttons:self.debug_buttons[cid].configure(bg=self.c["ban"] if debug else self.c["tile"],fg=self.c["bg"] if debug else self.c["text"] if info.get("excluded_skins") else self.c["muted"])
            if getattr(card,'signature',None)!=sig:
                card.signature=sig
                button=self.pack_buttons[cid]
                button.configure(state='normal' if pack_ready else 'disabled',
                                 bg=self.c['accent'] if pack_selected else self.c['tile'],
                                 fg=self.c['bg'] if pack_selected else self.c['text'])
                p.master.configure(width=portrait_size[0],height=portrait_size[1])
                self.paint_party_selection(card,p,name,thumb,row,cid,active,selected,tint)
                self.draw_party_portrait(p,cid,card.emphasis)
                name.configure(wraplength=preview_size[0])
                self.update_thumb(thumb,cid,skin,preview_size)
                if skin and info and not pack_selected and not is_pack_name(skin):
                    star.configure(text='★' if preferred else '☆',fg=self.c['star'] if preferred else self.c['muted'],command=lambda c=cid,s=skin:self.app.overlay_flag(c,s,'star'))
                    ban.configure(fg=self.c['ban'] if banned else self.c['muted'],command=lambda c=cid,s=skin:self.app.overlay_flag(c,s,'exclude'));edit.configure(command=lambda c=cid,s=skin:self.edit(c,s,'tall'))
                    for button,corner in ((star,'nw'),(ban,'ne'),(edit,'se')):self.corner(button,thumb,corner)
                else:
                    for button in (star,ban,edit):button.place_forget()
            placement=(x,card_width)
            # Moving and repainting a native child on different ticks can
            # expose stale pixels. Only a slot or layout change moves a card.
            if getattr(card,'placement',None)!=placement:
                card.place(x=x,y=0,width=card_width)
                card.placement=placement
        self.party_positions=newpos;self.motion=None
        if retarget and self.party_emphasis_job is None:self.animate_party_emphasis()

    def party_card_tint(self,active):
        if not active:return self.c['panel']
        return '#303b4c' if self.theme=='dark' else '#dceafa'

    def paint_party_selection(self,card,portrait,name,thumb,row,cid,active,selected,tint):
        card.itemconfigure(card.face,fill=tint)
        row.configure(bg=tint)
        portrait.master.configure(bg=tint)
        portrait.configure(bg=tint)
        thumb.configure(bg=tint)
        title='Traveler' if cid in TRAVELER_NAMES else cid
        name.configure(text=('● ' if active else '')+title,bg=tint,fg=self.c['accent'] if selected else self.c['text'],
                       font=self.font(11,'Segoe UI','bold' if selected else 'normal'))

    def draw_party_card_face(self,card):
        if not hasattr(card,'emphasis'):return
        remainder=1-card.emphasis
        side=round(self.px(5)*remainder)
        lift=round(self.px(8)*remainder)
        card.coords(card.face,side,lift,card.winfo_width()-side,card.winfo_height()-lift)

    def draw_party_portrait(self,label,cid,amount):
        size=(self.px(62+6*amount),self.px(56+6*amount))
        if getattr(label,'portrait_size',None)==size:return
        label.portrait_size=size
        label.image=self.img(cid,None,'portrait',size)
        label.configure(image=label.image or '',text='' if label.image else '—')

    def cancel_party_emphasis(self):
        if self.party_emphasis_job is not None:
            self.root.after_cancel(self.party_emphasis_job)
            self.party_emphasis_job=None

    def animate_party_emphasis(self):
        self.party_emphasis_job=None
        if self.stage!=1:return
        now=time.monotonic()
        moving=False
        for cid,(card,portrait,_,preview,*_) in self.party_cards.items():
            target=card.emphasis_target
            if card.emphasis==target:continue
            progress=min(1.,(now-card.emphasis_started)/.15)
            if progress<1:moving=True
            amount=target+(card.emphasis_from-target)*(1-progress)**3
            card.emphasis=preview.emphasis=amount
            self.draw_party_card_face(card)
            self.draw_party_portrait(portrait,cid,amount)
            for layer in preview.layers.values():self.resize_thumb_layer(preview,cid,layer)
        if moving:self.party_emphasis_job=self.root.after(self.motion_delay(),self.animate_party_emphasis)
    def bind_wheel(self,widget,callback,*,with_event=False):
        def scroll(event,delta):
            if delta:
                steps=(-1 if delta>0 else 1)*max(1,abs(delta)//120)
                if with_event:callback(event,steps)
                else:callback(steps)
            return 'break'
        widget.bind('<MouseWheel>',lambda event:scroll(event,event.delta))
        widget.bind('<Button-4>',lambda event:scroll(event,120))
        widget.bind('<Button-5>',lambda event:scroll(event,-120))

    def wheel_skin(self,cid,steps):
        if not self.wheel_window_ready(1):return
        # Inactive-window scrolling can also send the game's wheel to this widget.
        if not self.game_handles_wheel():
            return self.step_party_skin(cid,steps)

    def party_pack_selected(self,cid,skin):
        if not self.known(cid):return False
        info=self.app.manager.db.data['characters'][cid]
        if self.pending_icon_skin is not None and self.pending_icon_skin[0]==cid:
            return is_pack_name(skin)
        return is_pack_name(skin) or (is_pack_name(info.get('overlay_reloaded_skin')) and cid not in self.model.pending)

    def party_pack_preview(self,cid,name):
        manager=self.app.manager
        key=(cid,name)
        cache=self.party_pack_previews
        previous=cache.get(key)
        if previous is None or previous[0] is not manager:
            previous=cache[key]=(manager,known_pack(manager,cid,name))
        return previous[1]

    def loaded_party_pack(self,cid):
        info=self.collection_info(cid) or {}
        name=info.get('overlay_reloaded_skin')
        if not is_pack_name(name) or name not in info.get('known_skins',()) or cid in self.model.debug_skins:
            return None
        pack=self.party_pack_preview(cid,name)
        expected=info.get('overlay_loaded_pack_digest')
        if pack is None or (expected is not None and expected!=pack.digest):return None
        if expected is None and pack.modifiers and pack.previous_digest:return None
        return name,pack

    def collection_choices(self,cid,*,party=False):
        info=self.collection_info(cid)
        loaded=self.loaded_party_pack(cid) if party else None
        if loaded is None:
            current=self.skin(cid)
            return current,carousel_skins(info,current),None
        name,pack=loaded
        current=selected_variant(self.app.manager,cid,pack)
        members=[skin for skin in pack_member_names(self.app.manager,cid,pack)
                 if skin in info['known_skins'] and (skin==current or skin not in info['excluded_skins'])]
        if current not in members:
            current=name
            members.insert(0,name)
        return current,members,name

    def step_party_skin(self,cid,steps):
        if self.party_pack_selected(cid,self.skin(cid)):
            self.action_clicks.cancel()
            return self.app.switch_party_pack_from_wheel(cid,steps)
        pending=getattr(self,'pending_icon_skin',None)
        if abs(steps)>1 or (pending is not None and pending[0]==cid):
            self.action_clicks.cancel()
            return self.app.step_party_skin(cid,steps)
        return self.action(cid,'back' if steps<0 else 'next') if steps else False

    def bind_card_surface(self,widget,cid,body,canvas):
        widget.bind('<ButtonPress-1>',lambda e:self.card_press(e,cid))
        widget.bind('<ButtonRelease-1>',lambda e:self.card_release(e,cid,body))
        def scroll(steps):
            if self.party_pack_selected(cid,self.skin(cid)):
                self.wheel_skin(cid,steps)
            else:
                wheel_view(canvas,-120*steps)
        self.bind_wheel(widget,scroll)

    def bind_card_repeat(self,widget,cid):
        widget.party_card_id=cid
        widget.bindtags((CARD_REPEAT_TAG,*widget.bindtags()))
        for child in widget.winfo_children():self.bind_card_repeat(child,cid)

    def party_card_enter(self,event):
        cid=event.widget.party_card_id
        if cid==self.model.active==self.model.selected or self.card_drag is not None or event.state&0x100:return
        if (self.stage!=1 or not self.window_input_ready() or self.all_menu is not None
                or not self.app.overlay_allowed() or not self.sync_pointer()):return
        if not self.app.manual_select(cid,announce=False,persist=False):return
        self.cancel_party_hover()
        def finish():
            self.party_hover_job=None
            if self.model.active!=cid or not self.model.manual:return
            self.app.save_party()
            if self.stage==1 and self.window_input_ready():self.app.finish_manual_select(cid)
        self.party_hover_job=self.root.after(160,finish)

    def cancel_party_hover(self):
        if self.party_hover_job is not None:
            self.root.after_cancel(self.party_hover_job)
            self.party_hover_job=None

    def cancel_card_click(self):
        if self.card_feedback_job is not None:self.root.after_cancel(self.card_feedback_job)
        self.card_feedback_job=self.card_click=None

    def card_press(self,e,cid):
        self.action_clicks.cancel()
        self.card_drag=(cid,e.x_root,e.y_root,False)

    def card_repeat_press(self,e):
        if self.card_click is None or self.stage!=1 or not self.app.overlay_allowed():return
        cid,at,x,y=self.card_click
        elapsed=(e.time-at)&0xffffffff
        tx,ty=ActionClicks.tolerance()
        if (e.widget.party_card_id==cid and elapsed<=CARD_DOUBLE_CLICK_MS
                and abs(e.x_root-x)<=tx and abs(e.y_root-y)<=ty):
            self.cancel_card_click()
            self.card_drag=(cid,e.x_root,e.y_root,True)
            return 'break'

    def card_repeat_release(self,e):
        if self.card_drag is not None and self.card_drag[3]:
            return self.card_release(e,e.widget.party_card_id,self.party_body)

    def card_release(self,e,cid,body):
        drag=self.card_drag
        self.card_drag=None
        if drag is None or self.stage!=1 or self.body_hidden or not self.app.overlay_allowed():return
        pressed,x,y,double=drag
        if pressed!=cid:return
        if abs(e.x_root-x)>8:
            self.cancel_card_click()
            self.cancel_party_hover()
            target=min(self.model.party,key=lambda c:abs(e.x_root-body.winfo_rootx()-self.party_positions.get(c,(0,0))[0]-self.px(70)))
            self.model.move(cid,target)
            self.app.manual_select(cid)
            return 'break'
        if double:
            self.open_character(cid)
            return 'break'
        self.cancel_card_click()
        self.cancel_party_hover()
        if self.app.manual_select(cid,announce=False):
            self.card_click=(cid,e.time,e.x_root,e.y_root)
            def finish():
                self.card_feedback_job=self.card_click=None
                if self.stage==1 and not self.body_hidden:self.app.finish_manual_select(cid)
            self.card_feedback_job=self.root.after(CARD_DOUBLE_CLICK_MS+1,finish)
        return 'break'
    def collection_panel(self,parent):
        body=tk.Frame(parent,bg=self.c['bg']);body.pack(fill='both',expand=True,padx=self.px(6),pady=self.px(4))
        left=tk.Frame(body,bg=self.c['panel'],width=self.px(245));left.pack(side='left',fill='y',padx=(0,self.px(5)));left.pack_propagate(False)
        self.label(left,'파티 캐릭터' if self.party_view_return is not None else '캐릭터',font=('Segoe UI',12,'bold')).pack(anchor='w',padx=8,pady=(7,2))
        row=tk.Frame(left,bg=self.c['panel']);row.pack(fill='x',padx=7,pady=(0,5))
        self.label(row,'⌕',font=('Segoe UI Symbol',15)).pack(side='left',padx=(0,3))
        entry=tk.Entry(row,textvariable=self.search,bg=self.c['tile'],fg=self.c['text'],insertbackground=self.c['text'],relief='flat',font=self.font(11));entry.pack(side='left',fill='x',expand=True)
        self.search_entry=entry
        modes={'한글 ↑':'ko_asc','한글 ↓':'ko_desc','English ↑':'en_asc','English ↓':'en_desc','최근 편집':'edit_desc','오래된 편집':'edit_asc'}
        combo=tk.Menubutton(row,text='⇅',bg=self.c['tile'],fg=self.c['text'],activebackground=self.c['accent'],relief='flat',padx=5,pady=2,font=self.font(14));combo.pack(side='right',padx=(4,0))
        menu=tk.Menu(combo,tearoff=False,bg=self.c['panel'],fg=self.c['text'],activebackground=self.c['accent'],activeforeground=self.c['bg']);combo.configure(menu=menu)
        def change_sort(label):self.sort_mode=modes[label];self.fill_list()
        for label in modes:menu.add_command(label=label,command=lambda name=label:change_sort(name))
        if self.party_view_return is not None:row.pack_forget()
        self.list_canvas=tk.Canvas(left,bg=self.c['panel'],bd=0,highlightthickness=0);self.list_canvas.pack(side='left',fill='both',expand=True)
        self.list_scroll=AutoScroll(left,self.list_canvas,self.c,self.px(7),reserve_track=True)
        self.list_frame=tk.Frame(self.list_canvas,bg=self.c['panel']);item=self.list_canvas.create_window(0,0,window=self.list_frame,anchor='nw')
        self.list_frame.grid_columnconfigure(0,weight=1)
        canvas,frame=self.list_canvas,self.list_frame
        canvas.character_tail=0
        canvas.bind('<Configure>',lambda e:sync_region(canvas,frame,item,True,tail=canvas.character_tail))
        frame.bind('<Configure>',lambda e:sync_region(canvas,frame,item,tail=canvas.character_tail))
        self.bind_wheel(self.list_canvas,self.list_wheel)
        self.gridparent=tk.Frame(body,bg=self.c['panel']);self.gridparent.pack(side='right',fill='both',expand=True)
        toolbar=tk.Frame(self.gridparent,bg=self.c['panel'])
        toolbar.pack(fill='x',padx=7,pady=4)
        self.view_buttons={}
        if self.party_view_return is None:
            for icon,mode in [('≡',True),('▦',False)]:
                button=self.button(toolbar,icon,lambda m=mode:self.set_icon_mode(m),font=('Segoe UI Symbol',15),padx=5)
                button.pack(side='right',padx=1)
                self.view_buttons[mode]=button
        self.grid_title=self.label(toolbar,font=('Segoe UI',12,'bold'),justify='left',anchor='w')
        self.grid_title.pack(side='left',fill='x',expand=True,anchor='w')
        self.gridhost=tk.Frame(self.gridparent,bg=self.c['panel'])
        self.gridhost.pack(fill='both',expand=True)
        for margin in (body,left,self.list_canvas,self.list_frame,self.gridparent,toolbar,self.grid_title,self.gridhost):
            margin.bind('<Button-3>',lambda e:self.party_menu(e,self.model.selected))
        entry.bind('<KeyRelease>',lambda e:self.schedule_search())
        entry.bind('<FocusIn>',lambda e:self.poll_ime(entry))
        entry.bind('<FocusOut>',lambda e:self.stop_ime_poll(refresh=True))
        if not getattr(self,'search_trace',False):
            self.search.trace_add('write',self.search_changed)
            self.search_trace=True
        self.fill_list()
    def search_changed(self,*_):self.schedule_search()
    def search_query(self):
        committed=self.search.get()
        entry=self.search_entry
        if entry is None or not entry.winfo_exists() or entry.focus_get() is not entry:
            return committed
        composition=composition_text()
        if not composition:return committed
        first=entry.index('sel.first') if entry.selection_present() else entry.index('insert')
        last=entry.index('sel.last') if entry.selection_present() else first
        return composed_query(committed,composition,first,last)
    def poll_ime(self,entry):
        self.ime_job=None
        if entry is not self.search_entry or not entry.winfo_exists() or entry.focus_get() is not entry:
            return
        if self.last_query!=self.search_query():self.schedule_search()
        self.ime_job=self.root.after(40,lambda:self.poll_ime(entry))
    def stop_ime_poll(self,*,refresh=False):
        if self.ime_job is not None:
            self.root.after_cancel(self.ime_job)
            self.ime_job=None
        if refresh:self.schedule_search()
    def schedule_search(self):
        if self.search_job is not None:return
        def run():
            self.search_job=None
            if self.stage==2 and not self.body_hidden and self.search_entry is not None:
                query=self.search_query()
                if query!=self.last_query:
                    self.cancel_collection_wheel()
                    self.cancel_character_travel()
                    self.icon_drag=None
                    self.row_motion=0
                    self.fill_list(query)
        self.search_job=self.root.after(22,run)
    def collection_characters(self,query):
        db=self.app.manager.db if self.app.manager else None
        chars=db.data['characters'] if db else {}
        roster=dict.fromkeys((*chars,*TRAVELER_NAMES))
        return ranked_names(query,sort_characters(db,roster,self.sort_mode),lambda c:(c,ko_name(db,c)))

    def fill_list(self,query=None):
        if self.app.busy:return
        q=self.search_query() if query is None else query
        self.last_query=q
        self.filtered=self.party_view_ids() if self.party_view_return is not None else self.collection_characters(q)
        if self.model.selected not in self.filtered:self.model.selected=(self.model.active if self.party_view_return is not None and self.model.active in self.filtered else self.filtered[0]) if self.filtered else None
        self.fill_grid();self.draw_list()
    def draw_list(self):
        db=self.app.manager.db if self.app.manager else None
        order=(tuple(self.filtered),self.sort_mode)
        if getattr(self,'list_order',None)==order and self.list_items and getattr(self,'last_list_selected',None)==self.model.selected:return
        self.last_list_selected=self.model.selected
        if getattr(self,'list_order',None)!=order or not self.list_items:
            self.list_canvas.character_tail=0
            visible=set(self.filtered)
            for c,item in self.list_items.items():
                if c not in visible and item.winfo_manager():item.grid_remove()
            for index,c in enumerate(self.filtered):
                ko=ko_name(db,c);primary,secondary=(c,ko) if self.sort_mode.startswith('en') else (ko,c)
                item=self.list_items.get(c)
                if item is None:
                    item=self.button(self.list_frame,primary+'  '+secondary,lambda cid=c:self.list_select(cid,continuous=True),anchor='w',justify='left',wraplength=self.px(205),font=('Segoe UI',11),pady=self.px(5));self.list_items[c]=item
                    self.bind_wheel(item,lambda steps,cid=c:self.list_wheel(steps,cid))
                    item.bind('<Button-3>',lambda e,cid=c:self.party_menu(e,cid))
                    if self.party_view_return is not None:
                        item.bind('<Enter>',lambda e,cid=c:self.hover_character(cid))
                        item.bind('<Button-1>',lambda e,cid=c:self.party_character_click(e,cid))
                elif item.cget('text')!=primary+'  '+secondary:item.configure(text=primary+'  '+secondary)
                if not item.winfo_manager() or int(item.grid_info()['row'])!=index:
                    item.grid(row=index,column=0,sticky='ew',padx=3)
            self.list_order=order
        for c,item in self.list_items.items():
            selected=c==self.model.selected
            if getattr(item,'selected',None)!=selected:
                item.selected=selected;item.configure(bg=self.c['tile'] if selected else self.c['panel'],fg=self.c['accent'] if selected else self.c['text'])
        canvas=self.list_canvas
        selected=self.model.selected
        def reveal():
            if canvas is self.list_canvas and canvas.winfo_exists() and selected==self.model.selected:
                self.reveal_collection_character()
        self.root.after_idle(reveal)

    def reveal_collection_character(self,*,at_top=False):
        item=self.list_items.get(self.model.selected)
        if item is None:return
        canvas,frame=self.list_canvas,self.list_frame
        height=canvas.winfo_height()
        y=item.winfo_y()
        end=y+item.winfo_height()
        content=frame.winfo_reqheight()
        if at_top:
            canvas.character_tail=max(0,y+height-content)
        total=max(height,content+canvas.character_tail)
        canvas.configure(scrollregion=(0,0,canvas.winfo_width(),total))
        top=canvas.canvasy(0)
        if at_top or y<top:canvas.yview_moveto(y/total)
        elif end>top+height:canvas.yview_moveto(max(0,end-height)/total)
    def hover_character(self,cid):
        if cid and self.party_view_return is not None and not self.icon_drag and cid!=self.model.selected:
            self.list_select(cid,animate=False)
    def list_select(self,cid,*,animate=True,continuous=False):
        self.action_clicks.cancel()
        if self.app.busy:return
        if self.party_view_return is not None and cid not in self.party_view_ids():return
        self.clicks.cancel();old=self.model.selected
        if old==cid:return
        self.cancel_collection_wheel()
        if animate and self.icon_mode and self.party_view_return is None and old in self.filtered and cid in self.filtered:
            destination=self.filtered.index(cid)
            if continuous and self.icon_canvas is not None and hasattr(self.icon_canvas,'row_pitch'):
                origin=self.character_position(self.icon_canvas)
                if abs(destination-origin)>=3.5 or self.travel_job is not None:
                    self.travel_character_rows(self.icon_canvas,origin,destination)
                    return
            self.row_motion=destination-self.filtered.index(old)
        self.cancel_character_travel()
        self.applied_preview=None
        self.model.selected=cid;self.fill_grid();self.draw_list()

    def list_pack_members(self,cid,info):
        members=set()
        for name in pack_names(info):
            pack=self.party_pack_preview(cid,name)
            if pack is not None:members.update(pack_member_names(self.app.manager,cid,pack))
        return frozenset(members)

    def list_skin_title(self,cid,info,skin,pack_members):
        title=skin_title(info,skin,alternate=(cid,skin) in self.alias_view)
        if skin in pack_members and not is_pack_name(skin):return '[RSM 스킨] '+title
        return title

    def fill_grid(self):
        self.remember_scroll()
        newkey=self.model.selected
        if newkey!=self.scroll_key:self.scroll_value=0.;self.scroll_key=newkey
        cid=self.model.selected
        db=getattr(self.app.manager,'db',None)
        info=self.collection_info(cid)
        skins=()
        pack_members=frozenset()
        if info and not self.icon_mode:
            pack_members=self.list_pack_members(cid,info)
            skins=collection_skin_order(tuple(info['known_skins']),pack_members)
        key=('icons' if self.icon_mode and info else cid,self.icon_mode,skins)
        title=ko_name(db,cid)+'  '+cid+('  ●' if cid==self.model.active else '') if info else '스킨 없음'
        if key==self.grid_key:
            if title!=self.grid_title.cget('text'):self.grid_title.configure(text=title)
            if self.icon_mode and info:
                self.icon_panel();return
            if info:self.update_grid_cards(cid,info,self.skin(cid),pack_members=pack_members)
            return
        if self.list_skin_motion is not None:self.cancel_collection_wheel()
        previous=self.grid_page
        page=self.grid_page=tk.Frame(self.gridhost,bg=self.c['panel'])
        self.grid_cards={};self.icon_canvas=None;self.party_detail_canvas=None;self.grid_canvas=None
        page.bind('<Button-3>',lambda e:self.party_menu(e,self.model.selected))
        if not info:
            self.show_grid_page(previous,key,title)
            return
        if self.icon_mode:
            self.icon_panel()
            self.show_grid_page(previous,key,title)
            return
        current=self.skin(cid)
        canvas=tk.Canvas(page,bg=self.c['panel'],bd=0,highlightthickness=0);canvas.pack(side='left',fill='both',expand=True);self.grid_scroll=AutoScroll(page,canvas,self.c,self.px(7),reserve_track=True);self.grid_canvas=canvas
        grid=tk.Frame(canvas,bg=self.c['panel']);item=canvas.create_window(0,0,window=grid,anchor='nw');grid.bind('<Configure>',lambda e:sync_region(canvas,grid,item));canvas.bind('<Configure>',lambda e:sync_region(canvas,grid,item))
        def wheel(steps):self.queue_collection_wheel(steps,cid)
        for widget in (canvas,grid):self.bind_wheel(widget,wheel)
        canvas.bind('<Button-3>',lambda e:self.party_menu(e,cid));grid.bind('<Button-3>',lambda e:self.party_menu(e,cid))
        side=self.px(145)
        reserve=side+self.px(7)
        cols=max(1,(self.size()[0]-self.px(280))//(reserve+self.px(14)))
        for i,skin in enumerate((None,*skins)):
            banned=skin in info['excluded_skins'];chosen=skin==current
            card=tk.Frame(grid,bg=self.c['accent'] if chosen else self.c['tile'],highlightthickness=2,highlightbackground=self.c['accent'] if chosen else self.c['panel']);card.grid(row=i//cols,column=i%cols,padx=4,pady=4,sticky='n')
            thumb=tk.Frame(card,bg=self.c['tile'],width=reserve,height=reserve)
            thumb.pack(padx=2,pady=2)
            card.preview=self.label(thumb,bg=self.c['tile'],fg=self.c['muted'],font=('Segoe UI',9))
            card.preview.place(relx=.5,rely=.5,anchor='center')
            self.resize_grid_preview(card,cid,skin,chosen)
            self.bind_action(thumb,cid,'select',skin)
            for item in (thumb,card.preview):
                item.bind('<Button-3>',lambda event,s=skin:self.skin_context_menu(event,cid,s))
            card_title=self.list_skin_title(cid,info,skin,pack_members)
            name=self.label(card,card_title,bg=self.c['accent'] if chosen else self.c['tile'],fg=self.c['bg'] if chosen else self.c['text'],wraplength=side,font=('Segoe UI',11),justify='left');name.pack(fill='x')
            star=ban=edit=None
            if skin is not None:
                self.clicks.bind(name,(cid,skin,'name'),lambda double,c=cid,s=skin:self.name_action(c,s,double))
            if skin is not None and not is_pack_name(skin):
                star=self.square_button(card,'★' if info.get('preferred_skin')==skin else '☆',lambda s=skin:self.app.overlay_flag(cid,s,'star'),fg=self.c['star'] if info.get('preferred_skin')==skin else self.c['muted']);self.corner(star,thumb,'nw')
                ban=self.square_button(card,'⊘',lambda s=skin:self.app.overlay_flag(cid,s,'exclude'),fg=self.c['ban'] if banned else self.c['muted']);self.corner(ban,thumb,'ne')
                edit=self.square_button(card,'✎',lambda s=skin:self.edit(cid,s,'square'));self.corner(edit,thumb,'se')
            for widget in (card,thumb,*thumb.winfo_children(),name,star,ban,edit):
                if widget:self.bind_wheel(widget,wheel)
            self.grid_cards[skin]=(card,name,star,ban)
        self.show_grid_page(previous,key,title)
        self.restore_grid_scroll(self.scroll_value)
    def show_grid_page(self,previous,key,title):
        page=self.grid_page
        if previous is not None and self.gridhost.winfo_ismapped() and not self.layout_preparing:
            page.place(x=self.gridhost.winfo_width()+1,y=0,relwidth=1,relheight=1)
            self.root.update_idletasks()
            canvas=self.icon_canvas
            if canvas is not None and canvas.master is page and not canvas.party_view:
                self.cancel_icon_previews(canvas)
                self.load_icon_previews(canvas,prepare=True)
        page.place(x=0,y=0,relwidth=1,relheight=1)
        page.lift()
        if previous is not None:
            previous.place_forget()
            self.root.after_idle(previous.destroy)
        self.grid_key=key
        self.grid_title.configure(text=title)
        for mode,button in self.view_buttons.items():
            button.configure(fg=self.c['accent'] if self.icon_mode==mode else self.c['muted'])
    def restore_grid_scroll(self,fraction):
        canvas=self.grid_canvas
        if canvas is not None:
            self.root.after_idle(lambda:canvas.yview_moveto(fraction)
                                 if canvas.winfo_exists() and canvas is self.grid_canvas else None)
    def resize_grid_preview(self,card,cid,skin,chosen):
        side=self.px(145)+(self.px(7) if chosen else 0)
        if getattr(card,'preview_side',None)==side:return
        card.preview_side=side
        kind='portrait' if skin is None and cid in TRAVELER_NAMES else 'square'
        photo=self.img(cid,skin,kind,(side,side))
        card.preview.image=photo
        fallback='—' if kind=='portrait' else '기본' if skin is None else ''
        card.preview.configure(image=photo or '',text='' if photo else fallback)
        card.preview.place_configure(width=side,height=side)

    def update_grid_cards(self,cid,info,current,*,resize=True,pack_members=None):
        if pack_members is None:pack_members=self.list_pack_members(cid,info)
        for skin,(card,name,star,ban) in self.grid_cards.items():
            chosen=skin==current;preferred=info.get('preferred_skin')==skin;excluded=skin in info['excluded_skins']
            title=self.list_skin_title(cid,info,skin,pack_members)
            sig=(chosen,preferred,excluded,title)
            if resize:self.resize_grid_preview(card,cid,skin,chosen)
            if getattr(card,'signature',None)==sig:continue
            card.signature=sig;bg=self.c['accent'] if chosen else self.c['tile'];card.configure(bg=bg,highlightbackground=self.c['accent'] if chosen else self.c['panel']);name.configure(text=title,bg=bg,fg=self.c['bg'] if chosen else self.c['text'])
            if star:star.configure(text='★' if preferred else '☆',fg=self.c['star'] if preferred else self.c['muted'])
            if ban:ban.configure(fg=self.c['ban'] if excluded else self.c['muted'])
    def name_action(self,cid,skin,double):
        if self.app.busy:return
        if not double:
            key=(cid,skin)
            if key in self.alias_view:self.alias_view.remove(key)
            else:self.alias_view.add(key)
            self.fill_grid();return
        self.edit_skin_labels(cid,skin,'alias' if is_pack_name(skin) else 'both')

    def edit_skin_labels(self,cid,skin,field):
        if self.app.busy or (self.editor and self.editor.winfo_exists()):return
        w=tk.Toplevel(self.win);self.editor=w;w.title('스킨 이름 편집');w.configure(bg=self.c['bg']);w.attributes('-topmost',True);w.transient(self.win)
        name=tk.StringVar(value=skin);alias=tk.StringVar(value=metadata(self.app.manager.db.data['characters'][cid],skin).get('alias',''))
        for kind,label,var in [('name','실제 폴더 이름',name),('alias','별칭',alias)]:
            if field not in (kind,'both'):continue
            self.label(w,label,bg=self.c['bg']).pack(anchor='w',padx=12,pady=(10,3))
            entry=tk.Entry(w,textvariable=var,width=42,bg=self.c['tile'],fg=self.c['text'],insertbackground=self.c['text'],relief='flat')
            entry.pack(fill='x',padx=12,pady=3)
        warning=self.label(w,'' if field=='alias' else '폴더명 변경은 실제 디스크에 반영됩니다.',bg=self.c['bg'],fg=self.c['muted'],wraplength=self.px(300),justify='left');warning.pack(padx=12,pady=5)
        def done(error):
            if not w.winfo_exists():return
            if error:warning.configure(text=error,fg=self.c['ban'])
            else:
                w.destroy();self.editor=None
                self.activity()
        def save():
            if self.app.change_skin_file(cid,skin,'alias' if field=='alias' else 'name',
                                         name=name.get(),alias=alias.get(),done=done):
                warning.configure(text='저장 중…',fg=self.c['muted'])
        self.button(w,'저장',save).pack(fill='x',padx=12,pady=8);self.button(w,'취소',w.destroy).pack(fill='x',padx=12,pady=(0,8))
        entry.focus_set()
        w.bind('<Return>',lambda e:save())

    def skin_file_changed(self,cid,old,new,old_path):
        self.alias_view.discard((cid,old))
        self.alias_view.discard((cid,new))
        if old!=new:
            self.preview_paths.pop(old_path,None)
            self.party_pack_previews.pop((cid,old),None)
            for cache in (self.icon_entry_sources,self.icon_entry_jobs):
                for key in tuple(cache):
                    if key[1:3]==(cid,old):
                        item=cache.pop(key)
                        if cache is self.icon_entry_jobs:item.cancel()
            if self.applied_preview==(cid,old):self.applied_preview=None
        self.refresh_content(cid,invalidate=old!=new)
    def set_icon_mode(self,mode):
        self.action_clicks.cancel()
        self.icon_entry_action=None
        if self.party_view_return is None and self.icon_mode!=mode:
            if mode and self.prepare_icon_entry(False,self.model.selected,self.search_query(),
                                                lambda:self.set_icon_mode(mode)):return
            self.cancel_collection_wheel()
            self.cancel_character_travel()
            self.icon_mode=mode
            self.fill_grid()
    def toggle_icons(self):
        self.set_icon_mode(not self.icon_mode)
    def list_wheel(self,steps,cid=None):
        if self.game_handles_wheel():return
        if self.icon_mode:
            if not self.wheel_window_ready(2):return
            if self.party_view_return is not None:
                self.hover_character(cid)
                cid=self.model.selected
            else:
                cid=None
            self.queue_collection_wheel(steps,cid)
        else:
            wheel_view(self.list_canvas,-120*steps)

    def cancel_collection_wheel(self):
        if self.wheel_job is not None:self.root.after_cancel(self.wheel_job)
        self.wheel_job=None
        self.wheel_request=None
        self.list_skin_motion=None

    def queue_collection_wheel(self,steps,cid=None):
        if not self.wheel_window_ready(2) or self.game_handles_wheel() or not self.app.overlay_allowed() or self.icon_drag:return
        self.clicks.cancel()
        if cid is not None and not self.icon_mode:return self.queue_list_skin_motion(cid,steps)
        request=self.wheel_request
        if request and request[0]==cid:steps+=request[1]
        self.wheel_request=(cid,steps)
        if self.wheel_job is not None:return
        self.wheel_job=self.root.after(24,self.run_collection_wheel)

    def run_collection_wheel(self):
        cid,steps=self.wheel_request
        self.wheel_job=self.wheel_request=None
        if not steps or not self.wheel_window_ready(2) or self.game_handles_wheel() or not self.app.overlay_allowed():return
        if cid is None:
            self.move_character(steps,animate=True)
            return
        self.step_collection_skin(cid,steps)

    def queue_list_skin_motion(self,cid,steps):
        if cid!=self.model.selected or not self.known(cid):return False
        motion=self.list_skin_motion
        if motion is None:
            current=self.skin(cid)
            info=self.collection_info(cid)
            skins=carousel_skins(info,current,pack_members=self.list_pack_members(cid,info))
            index=target=skins.index(current)
        else:
            _,skins,index,target=motion
        destination=max(0,min(len(skins)-1,target+steps))
        if destination==target:return False
        self.clicks.cancel()
        self.action_clicks.cancel()
        self.list_skin_motion=(cid,skins,index,destination)
        if self.wheel_job is None:self.advance_list_skin_motion()
        return True

    def advance_list_skin_motion(self):
        self.wheel_job=None
        if self.list_skin_motion is None:return
        cid,skins,index,target=self.list_skin_motion
        if (not self.wheel_window_ready(2) or not self.app.overlay_allowed()
                or self.icon_mode or cid!=self.model.selected):
            self.cancel_collection_wheel()
            if self.stage==2 and self.grid_canvas is not None and cid==self.model.selected:
                self.update_grid_cards(cid,self.collection_info(cid),self.skin(cid))
            return
        if index==target:
            self.action(cid,'select',False,skins[target])
            return
        index+=1 if index<target else -1
        self.list_skin_motion=(cid,skins,index,target)
        self.update_grid_cards(cid,self.collection_info(cid),skins[index],resize=False)
        self.reveal_grid_skin(skins[index])
        self.wheel_job=self.root.after(45,self.advance_list_skin_motion)

    def step_collection_skin(self,cid,steps):
        if not self.icon_mode:return self.queue_list_skin_motion(cid,steps)
        if cid!=self.model.selected or not self.known(cid):return False
        current,skins,_=self.collection_choices(cid,party=self.party_view_return is not None)
        index=skins.index(current)
        target=max(0,min(len(skins)-1,index+steps))
        if index==target or not self.action(cid,'select',False,skins[target]):return False
        self.reveal_grid_skin(skins[target])
        return True

    def reveal_grid_skin(self,skin):
        canvas=self.grid_canvas
        card=self.grid_cards.get(skin) if canvas is not None else None
        if card:
            widget=card[0]
            top=canvas.canvasy(0)
            height=canvas.winfo_height()
            y=widget.winfo_y()
            end=y+widget.winfo_height()
            total=max(1,widget.master.winfo_reqheight())
            if y<top:canvas.yview_moveto(y/total)
            elif end>top+height:canvas.yview_moveto(max(0,end-height)/total)

    def party_collection_wheel(self,cid,steps):
        if not self.wheel_window_ready(2) or self.game_handles_wheel():return
        self.hover_character(cid)
        if cid==self.model.selected:self.queue_collection_wheel(steps,cid)
    def party_detail(self,cv,rows,top,rowh,width):
        # Separate canvas: horizontal drag in the carousel cannot overlap the previews.
        layout=(tuple(rows),width,rowh,top)
        if getattr(cv,'layout',None)!=layout:
            cv.delete('all');cv.configure(width=width);cv.layout=layout;cv.signatures={};cv.photos={};cv.preview_controls={}
        for i,char in enumerate(rows):
            info=self.collection_info(char)
            skin,_,package=self.collection_choices(char,party=True)
            if skin==package:skin=None
            focused=char==self.model.selected
            star=skin is not None and info.get('preferred_skin')==skin;ban=skin in info['excluded_skins']
            sig=(char,skin,focused,star,ban,package,char in self.model.debug_skins)
            tag=f'detail{i}'
            if cv.signatures.get(tag)==sig:continue
            cv.delete(tag);cv.signatures[tag]=sig;cv.photos[tag]=None
            cy=top+(i+.5)*rowh;bg=self.c['bg'] if focused else self.c['panel']
            cv.create_rectangle(0,cy-rowh/2,width,cy+rowh/2,fill=bg,outline='',tags=(tag,))
            side=max(12,int(min(width-self.px(6),rowh-self.px(6))*(1 if focused else .83)))
            x=width/2;y=cy-side/2
            image_tag=tag+'image';image_tags=(tag,image_tag,'preview')
            cv.create_rectangle(x-side/2,y,x+side/2,y+side,fill=self.c['tile'],outline=self.c['accent'] if focused else self.c['muted'],width=2 if focused else 1,tags=image_tags)
            photo=None
            if skin is not None or package is None:
                self.party_source(self.icon_canvas,char,skin)
                photo=self.party_photo(self.icon_canvas,char,skin,max(1,side-4),detail=True)
            if photo:cv.photos[tag]=photo;cv.create_image(x,y+side/2,image=photo,tags=image_tags)
            elif skin is None and package is None:cv.create_text(x,y+side/2,text='기본',fill=self.c['muted'],font=self.font(9),width=side-4,tags=image_tags)
            for control in ('star','ban','edit'):cv.preview_controls.pop(tag+control,None)
            if skin is not None and package is None and not is_pack_name(skin):
                btn=min(self.px(19),max(10,side//3));half=side/2
                for k,symbol,bx,by,color,fn in (
                    ('star','★' if star else '☆',x-half+btn/2,y+btn/2,self.c['star'] if star else self.c['text'],lambda c=char,s=skin:self.app.overlay_flag(c,s,'star')),
                    ('ban','⊘',x+half-btn/2,y+btn/2,self.c['ban'] if ban else self.c['text'],lambda c=char,s=skin:self.app.overlay_flag(c,s,'exclude')),
                    ('edit','✎',x+half-btn/2,y+side-btn/2,self.c['text'],lambda c=char,s=skin:self.edit(c,s,'square'))):
                    hit=tag+k;tags=(tag,hit)
                    cv.create_rectangle(bx-btn/2,by-btn/2,bx+btn/2,by+btn/2,fill=self.c['bg'],outline='',tags=tags)
                    cv.create_text(bx,by,text=symbol,fill=color,font=self.font(10,'Segoe UI Symbol'),tags=tags)
                    cv.preview_controls[hit]=fn
        def character_at(event):
            row=int((event.y-top)//rowh)
            return rows[row] if 0<=row<len(rows) else None
        def context_click(event):
            char=character_at(event)
            if char and 'preview' in cv.gettags('current'):return self.show_applied_preview(char)
            return self.party_menu(event,char or self.model.selected)
        def click_character(event):
            tags=cv.gettags('current')
            control=next((cv.preview_controls[tag] for tag in tags if tag in cv.preview_controls),None)
            char=character_at(event)
            if control is not None or 'preview' in tags:
                self.party_row_click=None
                if control is not None:control()
                elif char:self.list_select(char,animate=False)
                return 'break'
            return self.party_character_click(event,char)
        cv.bind('<Button-1>',click_character)
        cv.bind('<Button-3>',context_click)
        cv.bind('<Motion>',lambda e:self.hover_character(character_at(e)))
        cv.bind('<Enter>',lambda e:self.hover_character(character_at(e)))
        self.bind_wheel(cv,lambda e,steps:self.party_collection_wheel(character_at(e),steps),with_event=True)
    def party_source(self,canvas,cid,skin):
        key=(cid,skin)
        sources=canvas.party_sources
        if key in sources:
            sources.move_to_end(key)
            return sources[key]
        im=None
        kind='portrait' if skin is None else 'pack' if is_pack_name(skin) else 'icon'
        try:
            entry=self.icon_entry_key(cid,skin)
            if entry in self.icon_entry_sources:
                source=self.icon_entry_sources[entry]
                original=source[1] if source is not None else None
            else:
                path,box=self.preview_asset(cid,skin,kind)
                original=self.preview_pixels(path,kind,box,path.stat()) if path else None
            if original is not None:
                edge=max(128,self.party_detail_canvas.winfo_width())
                im=self.preview_size(original,kind,(edge,edge))
        except Exception:
            pass
        sources[key]=im
        if len(sources)>48:sources.popitem(last=False)
        return im

    def party_photo(self,canvas,cid,skin,side,angle=0,detail=False):
        key=(cid,skin,side,angle,detail)
        photo=canvas.party_photos.get(key)
        if photo is not None:return photo
        source=canvas.party_sources.get((cid,skin))
        if source is None:return None
        kind='portrait' if skin is None else 'pack' if is_pack_name(skin) else ('square' if detail else 'icon')
        photo=self.preview_photo(source.resize((side,side),Image.Resampling.BILINEAR),kind,(side,side),angle)
        canvas.party_photos.put(key,photo)
        return photo

    @staticmethod
    def decode_party_source(path,kind,box,edge,mods):
        if kind not in ('portrait','pack'):path=checked_path(mods,path)
        pixels=Overlay.read_preview(path,kind,box)
        return None if pixels is None else Overlay.preview_size(pixels,kind,(edge,edge))

    def icon_entry_key(self,cid,skin):
        box=self.store.get(cid,skin,'square') if skin is not None else None
        return self.app.manager.mods_path,cid,skin,tuple(box) if box else None

    @staticmethod
    def read_icon_entry(manager,cid,skin,box,portrait):
        try:
            if is_pack_name(skin):
                im=Overlay.read_preview(RESOURCE_ROOT/PACK_PREVIEW_FILE,'pack',None)
                return Overlay.preview_size(im,'pack',(288,288)) if im is not None else None
            path=portrait
            kind='portrait'
            if skin is not None:
                kind='icon'
                path=find_preview(manager.preview_folder(cid,skin))
                if path:path=checked_path(manager.mods_path,path)
            if not path:return None
            image=Overlay.read_preview(path,kind,box,draft_edge=288)
            if image is None:return None
            if kind=='portrait':
                image.thumbnail((288,288),Image.Resampling.LANCZOS)
                return image
            edge=min(288,*image.size)
            return ImageOps.fit(image,(edge,edge),Image.Resampling.LANCZOS)
        except Exception:
            return None

    def prepare_icon_entry(self,party,selected,query,action=None):
        manager=self.app.manager
        if not callable(getattr(manager,'preview_folder',None)):return False
        if action is None and self.icon_entry_action is not None:return False
        rows=self.party_view_ids() if party else self.collection_characters(query)
        if not rows:return False
        if not party:
            index=rows.index(selected) if selected in rows else 0
            start=max(0,min(index-3,len(rows)-6))
            rows=rows[max(0,start-2):start+8]
        wanted={}
        for cid in rows:
            current,skins,package=self.collection_choices(cid,party=party)
            center=skins.index(current)
            radius=3 if party else 5
            visible=skins[max(0,center-radius):center+radius+1]
            for skin in [*visible,package] if package is not None else visible:
                key=self.icon_entry_key(cid,skin)
                wanted[key]=None
        for key in wanted:
            if key in self.icon_entry_sources:self.icon_entry_sources.move_to_end(key)
        if action is not None:self.icon_entry_action=None
        for key in self.icon_entry_jobs.keys()-wanted.keys():
            self.icon_entry_jobs.pop(key).cancel()
        for key in wanted:
            if key in self.icon_entry_sources or key in self.icon_entry_jobs:continue
            _,cid,skin,box=key
            portrait=self.portrait_path(cid) if skin is None else None
            if skin is None and portrait is None:
                self.icon_entry_sources[key]=None
                continue
            self.icon_entry_jobs[key]=self.preview_decoder().submit(
                self.read_icon_entry,manager,cid,skin,box,portrait)
        if wanted.keys()<=self.icon_entry_sources.keys():return False
        if action is not None:
            self.icon_entry_action=(self.stage,self.page_body,wanted.keys(),action)
        if self.icon_entry_poll is None:self.icon_entry_poll=self.root.after(15,self.poll_icon_entry)
        return action is not None

    def poll_icon_entry(self):
        self.icon_entry_poll=None
        for key,future in list(self.icon_entry_jobs.items()):
            if future.done():
                image=future.result()
                self.icon_entry_sources[key]=(object(),image) if image is not None else None
                self.icon_entry_sources.move_to_end(key)
                del self.icon_entry_jobs[key]
        while len(self.icon_entry_sources)>120:self.icon_entry_sources.popitem(last=False)
        if self.icon_entry_jobs:self.icon_entry_poll=self.root.after(15,self.poll_icon_entry)
        entry=self.icon_entry_action
        if entry is None:return
        stage,page,wanted,action=entry
        if (stage!=self.stage or page is not self.page_body
                or self.body_hidden or self.capture_hidden or self.popup):
            self.icon_entry_action=None
        elif wanted<=self.icon_entry_sources.keys() and not self.app.busy:
            self.icon_entry_action=None
            action()
        elif self.icon_entry_poll is None:
            self.icon_entry_poll=self.root.after(30,self.poll_icon_entry)

    def clear_icon_entry_sources(self):
        # File/crop edits supersede any pending reads of the old pixels.
        if self.icon_entry_poll is not None:
            self.root.after_cancel(self.icon_entry_poll)
            self.icon_entry_poll=None
        for job in self.icon_entry_jobs.values():job.cancel()
        self.icon_entry_jobs.clear()
        self.icon_entry_sources.clear()
        self.icon_entry_action=None

    def preview_decoder(self):
        if self.party_decoder is None:
            self.party_decoder=ThreadPoolExecutor(max_workers=2)
            self.root.bind('<Destroy>',self.close_party_decoder,add='+')
        return self.party_decoder

    def close_party_decoder(self,event):
        if event.widget is self.root:
            self.clear_icon_entry_sources()
            self.party_decoder.shutdown(wait=False,cancel_futures=True)

    def queue_party_sources(self,canvas):
        if canvas.preview_job is not None or self.layout_preparing:return
        pending=canvas.party_preview_queue
        source_key=None
        state=None

        def load():
            nonlocal source_key,state
            if canvas is not self.icon_canvas or not canvas.winfo_exists():return
            future=getattr(canvas,'preview_future',None)
            if future is not None:
                if not future.done():
                    canvas.preview_job=self.root.after(self.motion_delay(),load)
                    return
                try:pixels=future.result()
                except Exception:pixels=None
                future=None
                canvas.preview_future=None
                if self.pending_icon_skin is None or self.pending_icon_skin[0]!=state['cid']:
                    canvas.party_sources[source_key]=pixels
                    if len(canvas.party_sources)>48:canvas.party_sources.popitem(last=False)
                if canvas.arc_rows.get(state['tag']) is state:
                    self.draw_party_arc(canvas,state,state['phase'])
            if not pending:
                canvas.preview_job=None
                return
            _,state=pending.popitem(last=False)
            cid=state['cid']
            if canvas.arc_rows.get(state['tag']) is state:
                if self.pending_icon_skin is not None and self.pending_icon_skin[0]==cid:
                    pending[state['tag']]=state
                else:
                    skins=state['skins']
                    first=max(0,math.ceil(state['phase']-3.35))
                    last=min(len(skins),math.floor(state['phase']+3.35)+1)
                    for index in range(first,last):
                        skin=self.party_arc_preview_skin(state,index)
                        source_key=(cid,skin)
                        if source_key in canvas.party_sources:continue
                        kind='portrait' if skin is None else 'pack' if is_pack_name(skin) else 'icon'
                        try:path,box=self.preview_asset(cid,skin,kind)
                        except Exception:path=None
                        if path:
                            edge=max(128,self.party_detail_canvas.winfo_width())
                            mods=self.app.manager.mods_path
                            future=canvas.preview_future=self.preview_decoder().submit(
                                Overlay.decode_party_source,path,kind,box,edge,mods)
                        else:
                            canvas.party_sources[source_key]=None
                            if len(canvas.party_sources)>48:canvas.party_sources.popitem(last=False)
                            self.draw_party_arc(canvas,state,state['phase'])
                        break
            canvas.preview_job=self.root.after(self.motion_delay(),load) if future is not None or pending else None

        canvas.preview_job=self.root.after_idle(load)

    @staticmethod
    def party_arc_preview_skin(state,index):
        package=state.get('package')
        return package if package is not None and index==state['pos'] else state['skins'][index]

    def draw_party_arc(self,canvas,state,phase):
        state['phase']=phase
        skins,tiles=state['skins'],state['tiles']
        first=max(0,math.ceil(phase-3.35))
        last=min(len(skins)-1,math.floor(phase+3.35))
        for index in list(tiles):
            if index<first or index>last:
                canvas.delete(tiles.pop(index)['tag'])
        for index in range(first,last+1):
            offset=index-phase
            dx,dy,side,angle=party_arc_pose(state['arc'],offset)
            x,y=state['x']+dx,state['y']+dy
            half=side/2
            rad=math.radians(angle)
            co,si=math.cos(rad),math.sin(rad)
            radius=max(1,side*.14)
            corners=((-half+radius,-half),(half-radius,-half),(half,-half),
                     (half,-half+radius),(half,half-radius),(half,half),
                     (half-radius,half),(-half+radius,half),(-half,half),
                     (-half,half-radius),(-half,-half+radius),(-half,-half))
            points=tuple(value for u,v in corners for value in (x+u*co-v*si,y+u*si+v*co))
            tile=tiles.get(index)
            if tile is None:
                hit=state['tag']+'skin'+str(index)
                tags=(state['tag'],hit,'party_arc_tile')
                outline=canvas.create_polygon(*points,smooth=True,fill=self.c['tile'],tags=tags)
                image=canvas.create_image(x,y,tags=tags)
                label=canvas.create_text(x,y,text='기본' if skins[index] is None else str(index),
                                         fill=self.c['muted'],font=self.font(10),tags=tags)
                tile=tiles[index]={'tag':hit,'outline':outline,'image':image,'label':label,'variant':None,
                                   'focus':None}
                canvas.bind_item(hit,'<ButtonPress-1>',lambda e,j=index:
                    self.icon_press(e,state['cid'],state['pos'],skins,state['tag'],j,state['pitch'],state),
                    group=state['tag'])
            canvas.coords(tile['outline'],*points)
            focus=abs(offset)<.5
            if tile['focus']!=focus:
                canvas.itemconfigure(tile['outline'],outline=self.c['accent'] if focus else self.c['panel'],width=2 if focus else 1)
                tile['focus']=focus
            canvas.coords(tile['image'],x,y)
            canvas.coords(tile['label'],x,y)
            variant=(max(1,2*round((side-4)/2)),2*round(angle/2))
            skin=self.party_arc_preview_skin(state,index)
            key=state['cid'],skin
            render_key=(skin,*variant)
            if tile['variant']==render_key:continue
            if key not in canvas.party_sources:
                canvas.party_preview_queue[state['tag']]=state
                continue
            photo=self.party_photo(canvas,*key,*variant)
            tile.update(variant=render_key,photo=photo)
            canvas.itemconfigure(tile['image'],image=photo or '',state='normal' if photo else 'hidden')
            canvas.itemconfigure(tile['label'],state='hidden' if photo else 'normal')
        if canvas.party_preview_queue:self.queue_party_sources(canvas)

    def animate_party_arc(self,canvas,state,start,end):
        state['animation']+=1
        serial=state['animation']
        interval=self.motion_delay(16)
        duration=max(interval*6,min(350,175+24*abs(end-start)))
        elapsed=0.
        last=time.monotonic()
        def tick():
            nonlocal elapsed,last
            if not canvas.winfo_exists() or canvas.arc_rows.get(state['tag']) is not state or state['animation']!=serial:return
            now=time.monotonic()
            # Resume from the last displayed shape after a delayed Tk callback.
            elapsed+=min(interval*1.5,(now-last)*1000)
            last=now
            progress=min(1.,elapsed/duration)
            fraction=progress*progress*(3-2*progress)
            self.draw_party_arc(canvas,state,start+(end-start)*fraction)
            if progress<1:self.root.after(interval,tick)
        self.draw_party_arc(canvas,state,start)
        self.root.after(interval,tick)

    def icon_panel(self):
        cid=self.model.selected;index=self.filtered.index(cid);db=getattr(self.app.manager,'db',None)
        party=self.party_view_return is not None
        if not party and self.visual_position is not None:
            index=round(self.bound_character_position(self.visual_position))
        cv=self.icon_canvas
        if cv is None:
            width=max(self.px(240),self.size()[0]-self.px(270))
            detail_width=round(width*.25) if party else 0
            if party:
                self.party_detail_canvas=OverlayCanvas(self.grid_page,bg=self.c['panel'],highlightthickness=0,width=detail_width)
                self.party_detail_canvas.pack(side='right',fill='y')
            cv=self.icon_canvas=OverlayCanvas(self.grid_page,bg=self.c['panel'],highlightthickness=0,width=width-detail_width,height=1)
            cv.party_view=party
            cv.preview_job=None
            cv.pack(side='left',fill='both',expand=True)
            def resized(_):
                if cv is self.icon_canvas:self.icon_panel()
            cv.bind('<Configure>',resized)
            cv.bind('<Destroy>',lambda _:self.cancel_icon_previews(cv))
            return
        width,height=cv.winfo_width(),cv.winfo_height()
        if min(width,height)<=1:return
        detail_width=self.party_detail_canvas.winfo_width() if party else 0
        self.draw_epoch+=1
        previous_top=cv.canvasy(0)
        cv.vertical_offset=0.
        center=width*.5;pitch=max(17,int((width-12)/11));rowh=height/6
        rows=self.filtered
        row_zoom=int(self.icon_zoom and not party)
        cv.character_index=index
        cv.row_pitch=rowh
        row_items={}
        if party:
            rows=list(self.filtered);n=len(rows);rowh=height/max(1.8,n);pitch,arc=party_arc_geometry(width,rowh,n,self.scale)
        top=(height-rowh*len(rows))/2 if party else 0
        if not party:
            cv.content_height=math.ceil(max(height,(len(rows)+row_zoom)*rowh))
            scrollregion=(0,0,width,cv.content_height)
            if getattr(cv,'character_region',None)!=scrollregion:
                cv.character_region=scrollregion
                cv.configure(scrollregion=scrollregion,yscrollincrement=1)
        viewport=(tuple(rows) if party else (),self.icon_zoom,width,height,party)
        moving=getattr(cv,'moving_tags',set());cv.moving_tags=set()
        if getattr(cv,'viewport',None)!=viewport:
            self.icon_drag=None
            self.cancel_icon_previews(cv)
            cv.delete('all');cv.row_signatures={};cv.row_photos={};cv.row_items={};cv.row_positions={};cv.arc_rows={};cv.preview_slots={};cv.viewport=viewport
            cv.icon_tiles={};cv.row_hits={};cv.rendered_sizes={};cv.icon_tile_serial=0
            cv.party_sources=OrderedDict();cv.party_photos=PreviewCache(8*1024**2);cv.party_preview_queue=OrderedDict()
            if not party:cv.create_line(center,0,center,cv.content_height,fill=self.c['accent'],width=2,tags=('centerline',))
        if not party:cv.coords('centerline',center,0,center,cv.content_height)
        visible={f'row:{char}' for char in rows}
        for tag in (cv.row_signatures.keys() | cv.row_positions.keys() | cv.row_items.keys())-visible:
            cv.delete(tag,tag+'label',tag+'band',tag+'zoom')
            cv.row_signatures.pop(tag,None)
            cv.row_positions.pop(tag,None)
            cv.row_items.pop(tag,None)
            cv.row_photos.pop(tag,None)
            cv.preview_slots.pop(tag,None)
            cv.icon_tiles.pop(tag,None)
            cv.row_hits.pop(tag,None)
            cv.rendered_sizes.pop(tag,None)
            cv.arc_rows.pop(tag,None)
            cv.party_preview_queue.pop(tag,None)
        for ordinal,char in enumerate(rows):
            focused=ordinal==index
            stretch=(.5 if focused else int(ordinal>index))*row_zoom
            cy=top+(ordinal+.5+stretch)*rowh
            rh=rowh*(1+row_zoom if focused else 1)
            info=self.collection_info(char)
            current,skins,package=self.collection_choices(char,party=party)
            pos=skins.index(current)
            tag=f'row:{char}'
            title=skin_title(info,current,alternate=(char,current) in self.alias_view) if party else None
            order=tuple(skins)
            sig=(current,order,focused,char==self.model.active,title,package)
            existing_arc=cv.arc_rows.get(tag)
            if (cv.row_signatures.get(tag)==sig and tag in cv.row_positions and tag in cv.row_items
                    and tag not in moving and tag+'label' not in moving and not (self.motion and self.motion[0]==char)):
                dy=cy-cv.row_positions[tag]
                if dy:
                    for item in (tag,tag+'label',tag+'band',tag+'zoom'):cv.move(item,0,dy)
                    cv.row_positions[tag]=cy
                row_items.update(cv.row_items[tag]);continue
            reuse_arc=existing_arc is not None and existing_arc['skins']==skins and existing_arc.get('package')==package
            if party and not reuse_arc:cv.delete(tag)
            cv.delete(tag+'label',tag+'band',tag+'zoom')
            cv.row_signatures.pop(tag,None)
            cv.row_positions[tag]=cy;local_items={}
            if focused:
                band=cv.create_rectangle(0,cy-rh/2,width,cy+rh/2,fill=self.c['bg'],outline='',tags=(tag+'band',));cv.tag_lower(band)
            heading_y=max(cy-rh/2+self.px(3),cy+min(dy-party_arc_extent(side,d) for d,(_,dy,side) in enumerate(arc))-self.px(19)) if party else cy-rh*.43
            cv.create_text(8,heading_y,text=ko_name(db,char)+'  '+char+('  ●' if party and char==self.model.active else ''),anchor='nw',fill=self.c['text'] if focused else self.c['muted'],font=self.font(10),tags=(tag+'label',))
            base=min(pitch-6,int(rh*.55));big=min(pitch+3,int(rh*.72))
            rpitch=pitch;limit=3 if party else 5
            if focused and self.icon_zoom and not party:
                rpitch=int(pitch*1.55);limit=3;base=min(rpitch-8,int(rh*.48));big=min(rpitch+4,int(rh*.63))
            if not party:big+=self.px(2)
            bounds=(0,cy-rh/2,width,cy+rh/2)
            if (party and not reuse_arc) or (not party and tag not in cv.row_hits):
                cv.row_hits[tag]=cv.create_rectangle(*bounds,outline='',fill='',tags=('row_hit',tag))
                cv.tag_lower(cv.row_hits[tag])
            elif not party:
                cv.coords(cv.row_hits[tag],*bounds)
            if party:
                # Fixed title outside the moving arc. Reuse the list name editor.
                name_tag=tag+'name';font=self.font(10);measure=tkfont.Font(root=cv,font=font)
                shown=title;available=max(1,width-self.px(16))
                if measure.measure(shown)>available:
                    while shown and measure.measure(shown+'…')>available:shown=shown[:-1]
                    shown+='…'
                name_y=min(cy+rh/2-self.px(5),cy+max(dy+party_arc_extent(side,d) for d,(_,dy,side) in enumerate(arc))+self.px(19))
                cv.create_text(center,name_y,text=shown,anchor='s',fill=self.c['accent'] if focused else self.c['text'],font=font,tags=(tag+'label',name_tag,'party_skin_name'))
                if current is not None:
                    key=((char,current,'party_name'),1)
                    def name_press(e,k=key,c=char,s=current):
                        self.action_clicks.cancel();cv.blank_press=None;self.icon_drag=None
                        return self.clicks.single(k,lambda double:self.name_action(c,s,double))
                    cv.bind_item(name_tag,'<Button-1>',name_press,group=tag+'label')
                    cv.bind_item(name_tag,'<Double-Button-1>',lambda e,k=key,c=char,s=current:self.clicks.double(k,lambda double:self.name_action(c,s,double)),group=tag+'label')
            if focused and self.icon_zoom and not party:
                cv.create_text(center,cy+rh*.40,text=skin_title(info,current),fill=self.c['accent'],font=self.font(10),width=width-self.px(25),tags=(tag+'label',))
            if focused and not party:
                cv.create_text(width-self.px(12),cy-rh*.38,text='🔍' if not self.icon_zoom else '−',fill=self.c['accent'],font=self.font(13,'Segoe UI Symbol'),tags=(tag+'zoom',));cv.bind_item(tag+'zoom','<Button-1>',lambda e:self.toggle_zoom())
            if self.motion and self.motion[0]==char and self.motion[1] in skins:oldpos=skins.index(self.motion[1])
            else:oldpos=pos
            if party:
                state=existing_arc if reuse_arc else {
                    'tag':tag,'cid':char,'skins':skins,'pos':pos,'arc':arc,'phase':oldpos,'package':package,
                    'pitch':rpitch,'x':center,'y':cy,'tiles':{},'animation':0,
                }
                cv.arc_rows[tag]=state
                if not reuse_arc:
                    if package is not None:self.party_source(cv,char,package)
                    for skin in skins[max(0,oldpos-3):oldpos+4]:
                        self.party_source(cv,char,skin)
                restart=state['pos']!=pos or not reuse_arc
                state['pos']=pos
                if restart:
                    start=self.arc_release[1] if self.arc_release and self.arc_release[0]==char else state['phase']
                    if start!=pos:self.animate_party_arc(cv,state,start,pos)
                    else:
                        state['animation']+=1
                        self.draw_party_arc(cv,state,pos)
                cv.row_items[tag]={}
                cv.row_signatures[tag]=sig
                continue
            offset=0.
            if self.motion and self.motion[0]==char:
                offset=max(-8*rpitch,min(8*rpitch,(pos-oldpos)*rpitch+self.drag_offset))
            first=pos-limit-max(0,math.ceil(offset/rpitch))
            last=pos+limit+max(0,math.ceil(-offset/rpitch))
            previews={}
            tiles=cv.icon_tiles.setdefault(tag,{})
            loaded=cv.row_photos.get(tag,{})
            sizes=cv.rendered_sizes.setdefault(tag,{})
            indices=range(max(0,first),min(len(skins),last+1))
            for skin in tiles.keys()-{skins[j] for j in indices}:
                item,_,image,_,_=tiles.pop(skin)
                cv.delete(item)
                loaded.pop(image,None)
                sizes.pop(image,None)
            for j in indices:
                skin=skins[j];x=center+(j-pos)*rpitch;side=big if j==pos else base
                half=side/2;x0,y0,x1,y1=x-half,cy-half,x+half,cy+half;r=max(2,side//7)
                points=(x0+r,y0,x0+r,y0,x1-r,y0,x1-r,y0,x1,y0,x1,y0+r,x1,y0+r,x1,y1-r,x1,y1-r,x1,y1,x1-r,y1,x1-r,y1,x0+r,y1,x0+r,y1,x0,y1,x0,y1-r,x0,y1-r,x0,y0+r,x0,y0+r,x0,y0)
                caption='기본' if skin is None else str(j)
                border=self.c['accent'] if j==pos else self.c['panel']
                line_width=2 if j==pos else 1
                bound=(pos,rpitch,j,order)
                if skin in tiles:
                    item,outline,image,label,old_bound=tiles[skin]
                    cv.coords(outline,*points)
                    cv.itemconfigure(outline,outline=border,width=line_width)
                    cv.coords(image,x,cy)
                    cv.coords(label,x,cy)
                    if old_bound[2]!=j:cv.itemconfigure(label,text=caption)
                else:
                    cv.icon_tile_serial+=1
                    item=f'skin:{cv.icon_tile_serial}';tags=(tag,item)
                    outline=cv.create_polygon(*points,smooth=True,fill=self.c['tile'],outline=border,width=line_width,tags=tags)
                    image=cv.create_image(x,cy,state='hidden',tags=tags)
                    label=cv.create_text(x,cy,text=caption,fill=self.c['muted'],font=self.font(10),tags=tags)
                    old_bound=None
                if old_bound!=bound:
                    cv.bind_item(item,'<ButtonPress-1>',lambda e,c=char,p=pos,ss=skins,t=tag,jj=j,pp=rpitch:self.icon_press(e,c,p,ss,t,jj,pp),group=tag)
                    tiles[skin]=(item,outline,image,label,bound)
                row_items[item]=char;local_items[item]=char
                previews[image]=(label,char,skin,max(1,side-4))
            cv.preview_slots[tag]=previews;cv.row_items[tag]=local_items
            cv.row_signatures[tag]=sig
            if offset:
                self.slide(cv,tag,offset,0,min(320,145+abs(pos-oldpos)*19))
        if party:
            self.party_detail(self.party_detail_canvas,rows,top,rowh,detail_width)
        else:
            position=index if self.visual_position is None else self.visual_position
            cv.target_top=self.character_view_top(cv,position)
            if self.row_motion and self.visual_position is None:
                self.glide_character_rows(cv,previous_top,min(.24,.14+abs(self.row_motion)*.023))
            else:
                self.set_character_view(cv,cv.target_top)
        self.row_motion=0;self.motion=None;self.drag_offset=0.
        def motion(e):
            d=self.icon_drag
            if not d:return
            dy=e.y-d['y']
            dx_total=e.x-d['x']
            if not party and d['axis'] is None:
                if max(abs(dy),abs(dx_total))<self.px(6):return
                d['axis']='y' if abs(dy)>abs(dx_total) else 'x'
                if d['axis']=='y':
                    self.cancel_collection_wheel()
                    self.action_clicks.cancel()
                    d['origin']=self.character_position(cv)
                    self.cancel_character_travel()
                    self.draw_epoch+=1
            if d['axis']=='y':
                now=time.monotonic()
                d['vertical_samples'].append((now,e.y))
                d['vertical_samples']=[item for item in d['vertical_samples'] if now-item[0]<.13]
                self.show_character_position(cv,d['origin']-dy/rowh)
                return
            if d['tag'] is None:return
            dx=e.x-d['lastx']
            state=d['arc']
            if state is None:
                cv.move(d['tag'],dx,0)
            else:
                if d['axis'] is None:
                    if abs(dx_total)<=5:return
                    d['axis']='x'
                    state['animation']+=1
                    d['start_phase']=state['phase']
                d['phase']=max(0.,min(len(d['skins'])-1,d['start_phase']-party_arc_steps(state['arc'],e.x-d['x'])))
                if not d.get('draw_queued'):
                    d['draw_queued']=True
                    def draw():
                        d['draw_queued']=False
                        if self.icon_drag is d and cv.winfo_exists():self.draw_party_arc(cv,state,d['phase'])
                    self.root.after_idle(draw)
            d['lastx']=e.x
            now=time.monotonic()
            d['samples'].append((now,e.x))
            d['samples']=[sample for sample in d['samples'] if now-sample[0]<.13]
        def release(e):
            if cv is not self.icon_canvas:return
            d=self.icon_drag
            if d and not party and d['axis'] is None and abs(e.y-d['y'])>max(abs(e.x-d['x']),self.px(6)):
                motion(e)
            self.icon_drag=None
            if not d:
                press=getattr(cv,'blank_press',None)
                pending_cid=press[2] if press and len(press)>2 else (
                    self.pending_icon_skin[0] if self.pending_icon_skin is not None else row_at(e))
                if press and self.action_clicks.icon_repeat(pending_cid,e.x_root,e.y_root):
                    self.action_clicks.cancel();self.app.overlay_reload()
                cv.blank_press=None;return
            cv.blank_press=None
            if d['axis']=='y':
                position=self.bound_character_position(d['origin']-(e.y-d['y'])/rowh)
                samples=d['vertical_samples']
                velocity=0.
                if len(samples)>1 and time.monotonic()-samples[-1][0]<.12:
                    velocity=(samples[-1][1]-samples[0][1])/max(.035,samples[-1][0]-samples[0][0])
                throw=max(-5.,min(5.,-velocity*.12/rowh))
                destination=round(self.bound_character_position(position+throw))
                self.travel_character_rows(cv,position,destination,from_swipe=True)
                return
            if d['tag'] is None:
                if d['axis'] is None and d['cid'] and d['cid']!=self.model.selected:
                    self.list_select(d['cid'])
                elif d['axis'] is None and self.action_clicks.icon_repeat(d['cid'],e.x_root,e.y_root):
                    self.action_clicks.cancel();self.app.overlay_reload()
                else:self.action_clicks.cancel()
                return
            dx=e.x-d['x'];samples=d['samples'];v=0.;now=time.monotonic()
            if len(samples)>1 and now-samples[-1][0]<.12:v=(samples[-1][1]-samples[0][1])/max(.015,samples[-1][0]-samples[0][0])
            state=d['arc']
            if state is not None and (d['axis']=='x' or abs(dx)>5):
                self.clicks.cancel()
                arc=state['arc']
                start=d['start_phase'] if d['axis']=='x' else state['phase']
                phase=max(0.,min(len(d['skins'])-1,start-party_arc_steps(arc,dx)))
                throw=max(-2*d['pitch'],min(2*d['pitch'],v*.10))
                target=max(0,min(len(d['skins'])-1,round(start-party_arc_steps(arc,dx+throw))))
                if target==state['pos']:
                    self.animate_party_arc(cv,state,phase,target)
                else:
                    self.arc_release=(d['cid'],phase)
                    try:
                        if not self.action(d['cid'],'select',False,d['skins'][target]):
                            if cv.winfo_exists():self.animate_party_arc(cv,state,phase,state['pos'])
                    finally:
                        self.arc_release=None
                return
            target=drag_target(d['pos'],dx,v,d['pitch'],len(d['skins'])) if abs(dx)>5 else d['j']
            if abs(dx)>5:
                self.clicks.cancel();self.drag_offset=dx;self.action(d['cid'],'select',False,d['skins'][target])
            elif d['cid']!=self.model.selected:
                if target==d['pos']:
                    self.list_select(d['cid'])
                else:
                    # Preserve one redraw: overlay_action selects the character and
                    # refreshes both the list and carousel after the folder change.
                    old=self.model.selected
                    if not party and old in self.filtered and d['cid'] in self.filtered:
                        self.row_motion=self.filtered.index(d['cid'])-self.filtered.index(old)
                    self.action_clicks.single(('icon',d['cid'],e.x_root,e.y_root),lambda:self.action(d['cid'],'select',False,d['skins'][target]))
            elif self.action_clicks.icon_repeat(d['cid'],e.x_root,e.y_root):
                self.action_clicks.cancel();self.app.overlay_reload()
            else:self.action_clicks.single(('icon',d['cid'],e.x_root,e.y_root),lambda:self.action(d['cid'],'select',False,d['skins'][target]))
        cv.bind('<B1-Motion>',motion);cv.bind('<ButtonRelease-1>',release)
        def row_at(e):
            if party:
                j=int((e.y-top)//rowh);return rows[j] if 0<=j<len(rows) else None
            row=math.floor(cv.canvasy(e.y)/rowh)
            if self.icon_zoom and row>index:row-=1
            return rows[row] if 0<=row<len(rows) else None
        if party:
            cv.bind('<Enter>',lambda e:self.hover_character(row_at(e)))
            cv.bind('<Motion>',lambda e:self.hover_character(row_at(e)))
            self.bind_wheel(cv,lambda e,steps:self.party_collection_wheel(row_at(e),steps),with_event=True)
        else:
            self.bind_wheel(cv,self.queue_collection_wheel)
        def blank_click(e):
            if not cv.winfo_exists():return
            if self.pending_icon_skin is not None and self.action_clicks.icon_repeat(self.pending_icon_skin[0],e.x_root,e.y_root):
                cv.blank_press=(e.x_root,e.y_root)
                return 'break'
            if self.icon_drag or cv.find_withtag('current') and any(t.startswith('skin') or t in ('party_skin_name','party_arc_tile') for t in cv.gettags('current')):
                cv.blank_press=None;return
            char=row_at(e);cv.blank_press=(e.x_root,e.y_root)
            if not party:
                self.icon_press(e,char,None,(),None,None,None)
                return
            if self.action_clicks.icon_repeat(char,e.x_root,e.y_root):return
            cv.blank_press=None
            return self.party_character_click(e,char)
        def context_click(event):
            tags=cv.gettags('current')
            if 'party_arc_tile' in tags:
                char=next((tag[4:] for tag in tags if tag.startswith('row:')),None)
            else:
                char=next((row_items[tag] for tag in tags if tag in row_items),None)
            if char:return self.show_applied_preview(char)
            return self.party_menu(event,row_at(event) or self.model.selected)
        cv.bind('<Button-1>',blank_click)
        cv.bind('<Button-3>',context_click)

    def cancel_character_travel(self):
        if self.travel_job is not None:self.root.after_cancel(self.travel_job)
        self.travel_job=None
        self.visual_position=None

    def bound_character_position(self,position):
        return max(0.,min(len(self.filtered)-1,position))

    def character_position(self,canvas):
        if self.visual_position is not None:return self.visual_position
        return self.bound_character_position(canvas.character_index-canvas.vertical_offset/canvas.row_pitch)

    def character_view_top(self,canvas,position):
        center=(position+.5+int(self.icon_zoom)*.5)*canvas.row_pitch
        return round(max(0.,min(canvas.content_height-canvas.winfo_height(),center-canvas.winfo_height()/2)))

    def set_character_view(self,canvas,top):
        canvas.yview_moveto(top/canvas.content_height)
        canvas.vertical_offset=canvas.target_top-canvas.canvasy(0)
        if not self.layout_preparing and getattr(canvas,'preview_job',None) is None:
            canvas.preview_job=self.root.after_idle(lambda:self.load_icon_previews(canvas))

    def load_icon_previews(self,canvas,*,prepare=False):
        # Party arcs schedule their own preview reads and have no icon slots.
        if getattr(canvas,'party_view',False):return
        canvas.preview_job=None
        if not canvas.winfo_exists() or canvas is not self.icon_canvas or not hasattr(canvas,'row_positions'):return
        top=canvas.canvasy(0)
        bottom=top+canvas.winfo_height()
        margin=canvas.row_pitch*(1. if prepare else 1.5)
        nearby=[tag for tag,center in canvas.row_positions.items()
                if tag in canvas.preview_slots and tag in canvas.rendered_sizes and top-margin<=center<=bottom+margin]
        for tag in canvas.row_photos.keys()-set(nearby):
            canvas.rendered_sizes[tag].clear()
            for image in canvas.row_photos.pop(tag):
                label,*_=canvas.preview_slots[tag][image]
                canvas.itemconfigure(image,image='',state='hidden')
                canvas.itemconfigure(label,state='normal')
        selected=f'row:{self.model.selected}'
        nearby.sort(key=lambda tag:(tag!=selected,max(top-canvas.row_positions[tag],canvas.row_positions[tag]-bottom,0)))
        started=time.monotonic()
        count=0
        deferred=False
        for tag in nearby:
            loaded=canvas.row_photos.setdefault(tag,{})
            sizes=canvas.rendered_sizes[tag]
            slots=canvas.preview_slots[tag]
            for image,(label,char,skin,side) in sorted(slots.items(),key=lambda item:-item[1][3]):
                if sizes.get(image)==side:continue
                if self.pending_icon_skin is not None and self.pending_icon_skin[0]==char:
                    deferred=True
                    break
                photo=self.img(char,skin,'portrait' if skin is None else 'icon',(side,side))
                sizes[image]=side
                if photo:
                    canvas.itemconfigure(image,image=photo,state='normal')
                    canvas.itemconfigure(label,state='hidden')
                    loaded[image]=photo
                elif image not in loaded:
                    loaded[image]=None
                count+=1
                if not prepare and (count>=5 or time.monotonic()-started>=.007):
                    canvas.preview_job=self.root.after(self.motion_delay(),lambda:self.load_icon_previews(canvas))
                    return
        if deferred and not prepare:
            canvas.preview_job=self.root.after(self.motion_delay(),lambda:self.load_icon_previews(canvas))

    def cancel_icon_previews(self,canvas):
        job=getattr(canvas,'preview_job',None)
        if job is not None:
            self.root.after_cancel(job)
            canvas.preview_job=None
        future=getattr(canvas,'preview_future',None)
        if future is not None:
            future.cancel()
            canvas.preview_future=None

    def show_character_position(self,canvas,position):
        starting=self.visual_position is None
        self.visual_position=self.bound_character_position(position)
        if starting or canvas.character_index!=round(self.visual_position):
            self.icon_panel()
        else:
            canvas.target_top=self.character_view_top(canvas,self.visual_position)
            self.set_character_view(canvas,canvas.target_top)

    def travel_character_rows(self,canvas,origin,destination,*,from_swipe=False):
        self.cancel_character_travel()
        self.row_motion=0
        self.visual_position=origin
        self.model.selected=self.filtered[destination]
        self.fill_grid()
        self.draw_list()
        distance=destination-origin
        duration=min(.5,.16+.045*abs(distance)) if from_swipe else min(1.15,.20+.032*abs(distance))
        max_step=max(.90,abs(distance)/30)
        begun=time.monotonic()
        def tick():
            self.travel_job=None
            if not canvas.winfo_exists() or canvas is not self.icon_canvas:return
            t=min(1.,(time.monotonic()-begun)/duration)
            progress=1-(1-t)**3 if from_swipe else t**3*(10+t*(-15+6*t))
            wanted=origin+distance*progress
            step=max(-max_step,min(max_step,wanted-self.visual_position))
            position=self.visual_position+step
            if t<1 or abs(position-destination)>.001:
                self.show_character_position(canvas,position)
                self.travel_job=self.root.after(self.motion_delay(),tick)
            else:
                self.visual_position=None
                self.icon_panel()
        tick()

    def glide_character_rows(self,canvas,start,duration):
        epoch=self.draw_epoch
        began=time.monotonic()
        end=canvas.target_top
        def tick():
            if not canvas.winfo_exists() or epoch!=self.draw_epoch:return
            progress=min(1.,(time.monotonic()-began)/duration)
            self.set_character_view(canvas,end+(start-end)*(1-progress)**3)
            if progress<1:self.root.after(self.motion_delay(),tick)
        tick()
    def toggle_zoom(self):
        self.action_clicks.cancel();self.icon_zoom=not self.icon_zoom;self.fill_grid();return 'break'
    def icon_press(self,e,cid,pos,skins,tag,j,pitch,arc=None):
        if not self.app.overlay_allowed():
            if self.action_clicks.icon_repeat(cid,e.x_root,e.y_root):
                self.icon_canvas.blank_press=(e.x_root,e.y_root,cid)
                return 'break'
            return
        if self.party_view_return is not None:
            self.party_row_click=None
            self.clicks.cancel()
        start=arc['phase'] if arc is not None else pos
        self.icon_canvas.blank_press=None
        now=time.monotonic()
        self.icon_drag=dict(cid=cid,pos=pos,skins=skins,tag=tag,j=j,pitch=pitch,
                            arc=arc,start_phase=start,phase=start,x=e.x,y=e.y,lastx=e.x,axis=None,
                            samples=[(now,e.x)],vertical_samples=[(now,e.y)])
    def edit(self,cid,skin,kind):
        self.action_clicks.cancel()
        if self.app.busy:return
        self.clicks.cancel()
        try:path=self.cached_preview(cid,skin)
        except Exception as exc:self.status(str(exc));return
        if not path:self.status('Preview 이미지 없음');return
        if self.editor and self.editor.winfo_exists():self.editor.lift();return
        try:
            with Image.open(path) as im:
                if im.width*im.height>ICON_DECODE_LIMIT:raise ValueError('편집 이미지가 2,400만 픽셀을 초과합니다.')
                source=ImageOps.exif_transpose(im).convert('RGB')
        except Exception as exc:self.status(str(exc));return
        w=tk.Toplevel(self.win);self.editor=w;w.title('대표 이미지 편집');w.attributes('-topmost',True);w.configure(bg=self.c['bg']);w.transient(self.win)
        ratio=105/150 if kind=='tall' else 1.;original=source.size;source.thumbnail((580,460),Image.Resampling.LANCZOS);iw,ih=source.size
        canvas=tk.Canvas(w,width=iw,height=ih,bg=self.c['bg'],highlightthickness=0);canvas.pack(padx=10,pady=10);photo=ImageTk.PhotoImage(source,master=w);canvas.image=photo;canvas.create_image(0,0,image=photo,anchor='nw')
        existing=self.store.get(cid,skin,kind);center=[.5,.5];zoom=tk.DoubleVar(value=1)
        if existing and len(existing)==4:
            center[:]=[(existing[0]+existing[2])/2,(existing[1]+existing[3])/2];zoom.set(max(1,min(6,min(original[0],original[1]*ratio)/((existing[2]-existing[0])*original[0]))))
        rect=canvas.create_rectangle(0,0,iw,ih,outline='#ffffff',width=3)
        def box():return crop_box(*original,ratio,*center,zoom.get())
        def redraw(*_):
            b=box();canvas.coords(rect,b[0]*iw,b[1]*ih,b[2]*iw,b[3]*ih)
        def move(e):center[:]=[e.x/max(1,iw),e.y/max(1,ih)];redraw()
        def wheel_zoom(steps):
            zoom.set(max(1.,min(6.,zoom.get()*1.12**(-steps))))
            redraw()
        canvas.bind('<Button-1>',move);canvas.bind('<B1-Motion>',move);redraw()
        self.bind_wheel(w,wheel_zoom)
        ttk.Scale(w,from_=1,to=6,variable=zoom,command=redraw).pack(fill='x',padx=12)
        self.label(w,'드래그로 위치 · 휠 또는 슬라이더로 크기 조정',bg=self.c['bg']).pack(pady=4)
        row=tk.Frame(w,bg=self.c['bg']);row.pack(pady=8)
        def save(reset=False):
            if self.app.busy:return
            try:self.store.set(cid,skin,kind,None if reset else box());touch(self.app.manager.db,cid,skin,edited=time.time_ns());self.cache.clear();self.clear_icon_entry_sources();w.destroy();self.editor=None;self.status('대표 이미지 저장');self.render()
            except Exception as exc:self.status(str(exc))
        self.button(row,'초기화',lambda:save(True)).pack(side='left',padx=4);self.button(row,'저장',save).pack(side='left',padx=4);self.button(row,'취소',w.destroy).pack(side='left',padx=4)
