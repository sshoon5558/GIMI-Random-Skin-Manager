
import tkinter as tk
from tkinter import ttk, messagebox


class SkinSettingsWindow:

    def __init__(self, parent, database):
        self.database = database

        self.window = tk.Toplevel(parent)
        self.window.title("캐릭터별 스킨 설정")
        self.window.geometry("720x650")
        self.window.minsize(600, 500)

        self.character = tk.StringVar()
        self.preferred = tk.StringVar()
        self.status = tk.StringVar(value="캐릭터를 선택하세요.")

        self.characters = sorted(
            database.data["characters"].keys(),
            key=str.casefold
        )

        self.build_ui()

        if self.characters:
            self.character_combo.current(0)
            self.load_character()

    def build_ui(self):
        main = ttk.Frame(self.window, padding=15)
        main.pack(fill="both", expand=True)

        ttk.Label(
            main,
            text="캐릭터별 스킨 설정",
            font=("Segoe UI", 17, "bold")
        ).pack(anchor="w", pady=(0, 12))

        # Character selection
        character_frame = ttk.LabelFrame(
            main, text="캐릭터 선택", padding=10
        )
        character_frame.pack(fill="x")

        self.character_combo = ttk.Combobox(
            character_frame,
            textvariable=self.character,
            values=self.characters,
            state="readonly"
        )
        self.character_combo.pack(fill="x")
        self.character_combo.bind(
            "<<ComboboxSelected>>",
            lambda event: self.load_character()
        )

        # Preferred skin
        preferred_frame = ttk.LabelFrame(
            main, text="최우선 스킨 (1개)", padding=10
        )
        preferred_frame.pack(fill="x", pady=10)

        self.preferred_combo = ttk.Combobox(
            preferred_frame,
            textvariable=self.preferred,
            state="readonly"
        )
        self.preferred_combo.pack(
            side="left", fill="x", expand=True
        )

        ttk.Button(
            preferred_frame,
            text="지정 해제",
            command=lambda: self.preferred.set("")
        ).pack(side="left", padx=(8, 0))

        ttk.Label(
            preferred_frame,
            text=(
                "선호 스킨은 랜덤 후보에도 포함됩니다.\n"
                "랜덤 확률을 높이지는 않습니다."
            ),
            justify="left"
        ).pack(anchor="w", pady=(8, 0))

        # Excluded skins
        excluded_frame = ttk.LabelFrame(
            main,
            text="제외 스킨 (여러 개 선택 가능)",
            padding=10
        )
        excluded_frame.pack(
            fill="both", expand=True
        )

        ttk.Label(
            excluded_frame,
            text=(
                "선택한 스킨은 랜덤 및 선호 복구에서 "
                "폴더 상태를 변경하지 않습니다."
            ),
            wraplength=650
        ).pack(anchor="w", pady=(0, 8))

        list_frame = ttk.Frame(excluded_frame)
        list_frame.pack(fill="both", expand=True)

        scrollbar = ttk.Scrollbar(
            list_frame, orient="vertical"
        )
        scrollbar.pack(side="right", fill="y")

        self.skin_list = tk.Listbox(
            list_frame,
            selectmode="extended",
            exportselection=False,
            font=("Segoe UI", 10),
            yscrollcommand=scrollbar.set
        )
        self.skin_list.pack(
            side="left", fill="both", expand=True
        )

        scrollbar.config(
            command=self.skin_list.yview
        )

        select_buttons = ttk.Frame(excluded_frame)
        select_buttons.pack(fill="x", pady=(8, 0))

        ttk.Button(
            select_buttons,
            text="전체 선택",
            command=self.select_all
        ).pack(side="left")

        ttk.Button(
            select_buttons,
            text="전체 해제",
            command=self.clear_selection
        ).pack(side="left", padx=6)

        # Save
        ttk.Button(
            main,
            text="설정 저장",
            command=self.save
        ).pack(fill="x", pady=(12, 5))

        ttk.Label(
            main,
            textvariable=self.status,
            foreground="#187a42",
            wraplength=650
        ).pack(anchor="w")

    def load_character(self):
        character = self.character.get()

        if not character:
            return

        info = self.database.data[
            "characters"
        ][character]

        skins = info["known_skins"]

        self.preferred_combo["values"] = [
            "", *skins
        ]

        self.preferred.set(
            info.get("preferred_skin") or ""
        )

        self.skin_list.delete(0, tk.END)

        for skin in skins:
            self.skin_list.insert(tk.END, skin)

        excluded = set(
            info.get("excluded_skins", [])
        )

        for index, skin in enumerate(skins):
            if skin in excluded:
                self.skin_list.selection_set(index)

        self.status.set(
            f"{character}: 스킨 {len(skins)}개"
        )

    def select_all(self):
        self.skin_list.selection_set(
            0, tk.END
        )

    def clear_selection(self):
        self.skin_list.selection_clear(
            0, tk.END
        )

    def save(self):
        character = self.character.get()

        if not character:
            return

        preferred = self.preferred.get() or None

        excluded = [
            self.skin_list.get(index)
            for index in self.skin_list.curselection()
        ]

        try:
            info = self.database.data[
                "characters"
            ][character]

            # Validate all settings before modifying data.
            if preferred and preferred not in info["known_skins"]:
                raise ValueError(
                    "최우선 스킨이 존재하지 않습니다."
                )

            if preferred in excluded:
                raise ValueError(
                    "최우선 스킨은 제외 목록에 넣을 수 없습니다."
                )

            # Save both settings together.
            info["preferred_skin"] = preferred
            info["excluded_skins"] = excluded

            self.database.save()

            self.status.set(
                f"저장 완료: 최우선 {preferred or '미지정'} / "
                f"제외 {len(excluded)}개"
            )

            messagebox.showinfo(
                "저장 완료",
                f"{character} 스킨 설정을 저장했습니다.",
                parent=self.window
            )

        except Exception as e:
            messagebox.showerror(
                "저장 오류",
                str(e),
                parent=self.window
            )
