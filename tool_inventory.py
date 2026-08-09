#!/usr/bin/env python3
"""
UTES Tool Room – Tool Inventory System
Supports keyboard scanners, Zebra MC3300U (DataWedge IP), phone app,
and command barcodes: CHECKOUT, CHECKIN, OUT, IN, CANCEL, CLEAR
"""

import customtkinter as ctk
from tkinter import messagebox
import sqlite3
from datetime import datetime
import os
import socket
import threading
import re

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tool_inventory.db")


def get_connection():
	conn = sqlite3.connect(DB_PATH)
	conn.row_factory = sqlite3.Row
	return conn


def init_db():
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("""
		CREATE TABLE IF NOT EXISTS users (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			name TEXT UNIQUE NOT NULL,
			phone TEXT
		)
	""")
	cur.execute("""
		CREATE TABLE IF NOT EXISTS tools (
			barcode TEXT PRIMARY KEY,
			name TEXT NOT NULL,
			description TEXT DEFAULT '',
			status TEXT DEFAULT 'available',
			current_user TEXT,
			checked_out_at TEXT
		)
	""")
	cur.execute("""
		CREATE TABLE IF NOT EXISTS history (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			tool_barcode TEXT NOT NULL,
			user_name TEXT NOT NULL,
			action TEXT NOT NULL,
			timestamp TEXT NOT NULL,
			FOREIGN KEY (tool_barcode) REFERENCES tools(barcode)
		)
	""")
	conn.commit()
	conn.close()


def prune_history(tool_barcode, keep=20):
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("""
		DELETE FROM history
		WHERE id NOT IN (
			SELECT id FROM history
			WHERE tool_barcode = ?
			ORDER BY timestamp DESC
			LIMIT ?
		) AND tool_barcode = ?
	""", (tool_barcode, keep, tool_barcode))
	conn.commit()
	conn.close()


def parse_cac_scan(raw: str) -> str:
	"""
	*** SCAN INTERPRETATION POINT ***

	Example raw input:
	  M1COKTHI01DCB6KGGREGORY JWATTS B35AUS NA00SGT ME5 9BE3JBF5QTPA5T5

	Clean result:
	  SGT GREGORY J WATTS
	"""
	if not raw:
		return ""

	text = "".join(ch for ch in raw.strip().upper() if ch.isprintable())
	text = " ".join(text.split())

	# Rank after NA00
	rank = ""
	m = re.search(r"NA00([A-Z]{2,5})\b", text)
	if m:
		rank = m.group(1)

	before = text.split("NA00", 1)[0].strip() if "NA00" in text else text

	# Split card-id ending (digit + short letters) from long first name
	# e.g. ...6KG + GREGORY
	before = re.sub(r"([0-9][A-Z]{0,2})([A-Z]{5,})\b", r"\1 \2", before)

	tokens = before.split()

	# Drop trailing tokens that contain digits (B35AUS, etc.)
	while tokens and re.search(r"[0-9]", tokens[-1]):
		tokens.pop()

	# Collect pure alphabetic tokens from the right
	name_parts = []
	for t in reversed(tokens):
		if not t.isalpha():
			break
		name_parts.insert(0, t)

	# Drop leading short junk from card prefix (KG, etc.)
	while name_parts and len(name_parts[0]) < 4:
		name_parts.pop(0)

	# Split glued middle-initial + surname on last token only (JWATTS -> J WATTS)
	if len(name_parts) >= 2:
		last = name_parts[-1]
		mi = re.match(r"^([A-Z])([A-Z]{4,})$", last)
		if mi:
			name_parts[-1] = mi.group(1)
			name_parts.append(mi.group(2))

	name = " ".join(name_parts)

	if rank and name:
		return f"{rank} {name}"
	return name or text


def parse_tool_barcode(raw: str) -> str:
	return raw.strip().upper()


def get_or_create_user(name: str, phone: str = "") -> bool:
	if not name:
		return False
	conn = get_connection()
	cur = conn.cursor()
	try:
		cur.execute("INSERT INTO users (name, phone) VALUES (?, ?)", (name, phone))
		conn.commit()
		return True
	except sqlite3.IntegrityError:
		return False
	finally:
		conn.close()


def update_user_phone(name: str, phone: str):
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("UPDATE users SET phone = ? WHERE name = ?", (phone, name))
	conn.commit()
	conn.close()


def get_user_phone(name: str) -> str:
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("SELECT phone FROM users WHERE name = ?", (name,))
	row = cur.fetchone()
	conn.close()
	return (row["phone"] or "") if row else ""


def add_tool(barcode: str, name: str, description: str = "") -> tuple:
	barcode = parse_tool_barcode(barcode)
	if not barcode or not name:
		return False, "Barcode and name are required."
	conn = get_connection()
	cur = conn.cursor()
	try:
		cur.execute(
			"INSERT INTO tools (barcode, name, description) VALUES (?, ?, ?)",
			(barcode, name.strip(), description.strip())
		)
		conn.commit()
		return True, "Tool added successfully."
	except sqlite3.IntegrityError:
		return False, "A tool with that barcode already exists."
	finally:
		conn.close()


def get_tool(barcode: str):
	barcode = parse_tool_barcode(barcode)
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("SELECT * FROM tools WHERE barcode = ?", (barcode,))
	row = cur.fetchone()
	conn.close()
	return dict(row) if row else None


def checkout_tool(barcode: str, user_name: str) -> tuple:
	tool = get_tool(barcode)
	if not tool:
		return False, f"No tool found with barcode: {barcode}"
	if tool["status"] == "checked_out":
		return False, f"Tool is already checked out to {tool['current_user']}"
	now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("""
		UPDATE tools SET status = 'checked_out', current_user = ?, checked_out_at = ?
		WHERE barcode = ?
	""", (user_name, now, barcode))
	cur.execute("""
		INSERT INTO history (tool_barcode, user_name, action, timestamp)
		VALUES (?, ?, 'out', ?)
	""", (barcode, user_name, now))
	conn.commit()
	conn.close()
	prune_history(barcode)
	return True, f"Checked OUT to {user_name}"


def checkin_tool(barcode: str, user_name=None) -> tuple:
	tool = get_tool(barcode)
	if not tool:
		return False, f"No tool found with barcode: {barcode}"
	if tool["status"] != "checked_out":
		return False, "Tool is already available (not checked out)."
	now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
	returning_user = tool["current_user"]
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("""
		UPDATE tools SET status = 'available', current_user = NULL, checked_out_at = NULL
		WHERE barcode = ?
	""", (barcode,))
	cur.execute("""
		INSERT INTO history (tool_barcode, user_name, action, timestamp)
		VALUES (?, ?, 'in', ?)
	""", (barcode, returning_user, now))
	conn.commit()
	conn.close()
	prune_history(barcode)
	return True, f"Checked IN (was held by {returning_user})"


def search_tools(query: str = "", status_filter: str = "all"):
	conn = get_connection()
	cur = conn.cursor()
	sql = "SELECT * FROM tools WHERE 1=1"
	params = []
	if query:
		sql += " AND (barcode LIKE ? OR name LIKE ? OR description LIKE ?)"
		q = f"%{query}%"
		params.extend([q, q, q])
	if status_filter == "available":
		sql += " AND status = 'available'"
	elif status_filter == "checked_out":
		sql += " AND status = 'checked_out'"
	sql += " ORDER BY name"
	cur.execute(sql, params)
	rows = [dict(r) for r in cur.fetchall()]
	conn.close()
	return rows


def get_history(tool_barcode: str, limit: int = 20):
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("""
		SELECT * FROM history WHERE tool_barcode = ?
		ORDER BY timestamp DESC LIMIT ?
	""", (tool_barcode, limit))
	rows = [dict(r) for r in cur.fetchall()]
	conn.close()
	return rows


def get_all_users():
	conn = get_connection()
	cur = conn.cursor()
	cur.execute("SELECT * FROM users ORDER BY name")
	rows = [dict(r) for r in cur.fetchall()]
	conn.close()
	return rows


def get_current_checkouts():
	return search_tools(status_filter="checked_out")


class ScanListener:
	def __init__(self, app, host="0.0.0.0", port=9100):
		self.app = app
		self.host = host
		self.port = port
		self.sock = None
		self.running = False

	def start(self):
		self.running = True
		t = threading.Thread(target=self._listen, daemon=True)
		t.start()
		print(f"[ScanListener] Listening on port {self.port}")

	def stop(self):
		self.running = False
		if self.sock:
			try:
				self.sock.close()
			except Exception:
				pass

	def _listen(self):
		self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
		try:
			self.sock.bind((self.host, self.port))
			self.sock.listen(5)
			self.sock.settimeout(1.0)
		except Exception as e:
			print(f"[ScanListener] Could not bind: {e}")
			return
		while self.running:
			try:
				client, addr = self.sock.accept()
				data = b""
				while True:
					chunk = client.recv(1024)
					if not chunk:
						break
					data += chunk
					if b"\n" in data or b"\r" in data:
						break
				client.close()
				text = data.decode("utf-8", errors="ignore").strip()
				if text:
					self.app.after(0, lambda t=text: self.app.process_scan(t))
			except socket.timeout:
				continue
			except Exception as e:
				if self.running:
					print(f"[ScanListener] error: {e}")


class ToolInventoryApp(ctk.CTk):
	def __init__(self):
		super().__init__()
		self.title("UTES Tool Room  •  Tool Inventory")
		self.geometry("1180x720")
		self.minsize(1000, 620)

		self.current_user = None
		self.pending_action = None  # None | "out" | "in"
		self.last_action_msg = ctk.StringVar(value="Ready. Scan a CAC or command barcode.")

		self._build_header()
		self._build_tabs()

		self.after(200, lambda: self.user_entry.focus_set())
		self.scan_listener = ScanListener(self, port=9100)
		self.scan_listener.start()
		self.protocol("WM_DELETE_WINDOW", self._on_close)

	def _on_close(self):
		if hasattr(self, "scan_listener"):
			self.scan_listener.stop()
		self.destroy()

	# Central scan processor – used by keyboard, Wi-Fi, and command barcodes
	def process_scan(self, raw: str):
		text = raw.strip()
		if not text:
			return
		upper = text.upper()

		# Cancel / Clear
		if upper in ("CANCEL", "CLEAR", "ABORT", "*CANCEL*", "*CLEAR*"):
			self._clear_user()
			self.last_action_msg.set("Transaction cancelled – user cleared.")
			return

		# Command barcodes
		if upper in ("CHECKOUT", "OUT", "*OUT*", "CHECK-OUT"):
			self.pending_action = "out"
			self.last_action_msg.set("MODE: CHECK OUT  →  now scan the tool")
			self._update_mode_display()
			self.tool_entry.delete(0, "end")
			self.tool_entry.focus_set()
			return

		if upper in ("CHECKIN", "IN", "*IN*", "CHECK-IN"):
			self.pending_action = "in"
			self.last_action_msg.set("MODE: CHECK IN  →  now scan the tool")
			self._update_mode_display()
			self.tool_entry.delete(0, "end")
			self.tool_entry.focus_set()
			return

		# Prefixed commands from phone app
		if upper.startswith("USER:"):
			self._set_user(text[5:].strip())
			return
		if upper.startswith("OUT:"):
			self._do_checkout(text[4:].strip())
			return
		if upper.startswith("IN:"):
			self._do_checkin(text[3:].strip())
			return

		# Pending action from a previous command barcode
		if self.pending_action == "out":
			self._do_checkout(text)
			self.pending_action = None
			self._update_mode_display()
			self.tool_entry.delete(0, "end")
			return
		if self.pending_action == "in":
			self._do_checkin(text)
			self.pending_action = None
			self._update_mode_display()
			self.tool_entry.delete(0, "end")
			return

		# Normal flow
		if self.current_user is None:
			self._set_user(text)
		else:
			self.tool_entry.delete(0, "end")
			self.tool_entry.insert(0, text)
			self._auto_tool_action(text)

	def _update_mode_display(self):
		if self.pending_action == "out":
			self.mode_label.configure(text="MODE: CHECK OUT", text_color=("#b45309", "#f59e0b"))
		elif self.pending_action == "in":
			self.mode_label.configure(text="MODE: CHECK IN", text_color=("#15803d", "#4ade80"))
		else:
			self.mode_label.configure(text="MODE: AUTO", text_color=("#6b7280", "#9ca3af"))

	def _set_user(self, name: str):
		name = parse_cac_scan(name)
		if not name:
			messagebox.showwarning("Empty Scan", "No usable name found in the scan data.")
			return
		created = get_or_create_user(name)
		existing_phone = get_user_phone(name)
		if created or not existing_phone:
			phone = self._prompt_for_phone(name)
			if phone:
				update_user_phone(name, phone)
				if hasattr(self, "user_list"):
					self._refresh_user_list()
		self.current_user = name
		self.user_display.configure(text=f"User:  {name}")
		self.user_entry.delete(0, "end")
		self.tool_entry.focus_set()
		msg = f"User set: {name}"
		if created:
			msg += "  (new user)"
		self.last_action_msg.set(msg)

	def _do_checkout(self, barcode: str):
		barcode = parse_tool_barcode(barcode)
		if not barcode:
			self.last_action_msg.set("CHECK OUT failed: empty barcode")
			return
		if not self.current_user:
			messagebox.showwarning("No User", "Scan a user / CAC first.")
			self.last_action_msg.set("CHECK OUT failed: no user set")
			return
		ok, msg = checkout_tool(barcode, self.current_user)
		self.last_action_msg.set(msg)
		if ok:
			self._refresh_checkout_preview()
			self._refresh_tool_list()
			self._clear_user(silent=True)
		else:
			messagebox.showwarning("Check Out Failed", msg)

	def _do_checkin(self, barcode: str):
		barcode = parse_tool_barcode(barcode)
		if not barcode:
			self.last_action_msg.set("CHECK IN failed: empty barcode")
			return
		ok, msg = checkin_tool(barcode)
		self.last_action_msg.set(msg)
		if ok:
			self._refresh_checkout_preview()
			self._refresh_tool_list()
			self._clear_user(silent=True)
		else:
			messagebox.showwarning("Check In Failed", msg)

	def _auto_tool_action(self, barcode: str):
		tool = get_tool(barcode)
		if not tool:
			messagebox.showerror("Unknown Tool", f"No tool registered with barcode:\n{barcode}")
			return
		if tool["status"] == "available":
			if not self.current_user:
				messagebox.showwarning("No User", "Scan a CAC / set a user before checking a tool out.")
				return
			ok, msg = checkout_tool(barcode, self.current_user)
		else:
			ok, msg = checkin_tool(barcode)
		self.last_action_msg.set(msg)
		if ok:
			self._refresh_checkout_preview()
			self._refresh_tool_list()
			self._clear_user(silent=True)
		else:
			messagebox.showwarning("Action Failed", msg)

	def _clear_user(self, silent=False):
		self.current_user = None
		self.pending_action = None
		self.user_display.configure(text="No user selected")
		self.user_entry.delete(0, "end")
		self.tool_entry.delete(0, "end")
		self.user_entry.focus_set()
		self._update_mode_display()
		if not silent:
			self.last_action_msg.set("User cleared.")

	def _prompt_for_phone(self, name: str) -> str:
		dialog = ctk.CTkToplevel(self)
		dialog.title("Phone Number Required")
		dialog.geometry("420x220")
		dialog.transient(self)
		dialog.grab_set()
		dialog.focus_force()
		result = {"phone": ""}
		ctk.CTkLabel(dialog, text=f"User:  {name}",
					 font=ctk.CTkFont(size=16, weight="bold")).pack(pady=(20, 8))
		ctk.CTkLabel(dialog, text="Enter phone number:").pack()
		phone_entry = ctk.CTkEntry(dialog, width=260, height=36, placeholder_text="e.g. 801-555-1234")
		phone_entry.pack(pady=8)
		phone_entry.focus_set()
		def on_ok():
			result["phone"] = phone_entry.get().strip()
			dialog.destroy()
		def on_cancel():
			dialog.destroy()
		btn_row = ctk.CTkFrame(dialog, fg_color="transparent")
		btn_row.pack(pady=16)
		ctk.CTkButton(btn_row, text="Save", width=100, command=on_ok).pack(side="left", padx=8)
		ctk.CTkButton(btn_row, text="Skip", width=100, fg_color="#555", command=on_cancel).pack(side="left", padx=8)
		phone_entry.bind("<Return>", lambda e: on_ok())
		self.wait_window(dialog)
		return result["phone"]

	def _build_header(self):
		header = ctk.CTkFrame(self, height=70, corner_radius=0)
		header.pack(fill="x")
		header.pack_propagate(False)
		ctk.CTkLabel(header, text="UTES Tool Room",
					 font=ctk.CTkFont(family="Segoe UI", size=22, weight="bold")).pack(
			side="left", padx=24, pady=18)
		self.mode_label = ctk.CTkLabel(header, text="MODE: AUTO",
									   font=ctk.CTkFont(size=13, weight="bold"),
									   text_color=("#6b7280", "#9ca3af"))
		self.mode_label.pack(side="left", padx=20)
		self.status_label = ctk.CTkLabel(header, textvariable=self.last_action_msg,
										 font=ctk.CTkFont(size=13),
										 text_color=("#1a7a3a", "#4ade80"))
		self.status_label.pack(side="right", padx=24)

	def _build_tabs(self):
		self.tabview = ctk.CTkTabview(self, corner_radius=12)
		self.tabview.pack(fill="both", expand=True, padx=16, pady=(8, 16))
		self.tab_ops = self.tabview.add("Operations")
		self.tab_tools = self.tabview.add("Tools")
		self.tab_users = self.tabview.add("Users")
		self.tab_search = self.tabview.add("Search / Status")
		self._build_operations_tab()
		self._build_tools_tab()
		self._build_users_tab()
		self._build_search_tab()

	def _build_operations_tab(self):
		left = ctk.CTkFrame(self.tab_ops, corner_radius=12)
		left.pack(side="left", fill="both", expand=True, padx=(0, 8), pady=8)

		user_frame = ctk.CTkFrame(left, fg_color="transparent")
		user_frame.pack(fill="x", padx=16, pady=(16, 8))
		ctk.CTkLabel(user_frame, text="1.  SCAN COMMON ACCESS CARD  (or type name)",
					 font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w")
		entry_row = ctk.CTkFrame(user_frame, fg_color="transparent")
		entry_row.pack(fill="x", pady=(6, 0))
		self.user_entry = ctk.CTkEntry(entry_row, placeholder_text="Scan CAC / name here…",
									   height=42, font=ctk.CTkFont(size=16))
		self.user_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
		self.user_entry.bind("<Return>", lambda e: self.process_scan(self.user_entry.get()))
		ctk.CTkButton(entry_row, text="Set User", width=100, height=42,
					  command=lambda: self.process_scan(self.user_entry.get())).pack(side="left", padx=(0, 8))
		ctk.CTkButton(entry_row, text="Clear", width=80, height=42, fg_color="#444", hover_color="#666",
					  command=self._clear_user).pack(side="left")
		self.user_display = ctk.CTkLabel(user_frame, text="No user selected",
										 font=ctk.CTkFont(size=18, weight="bold"),
										 text_color=("#0a5c9e", "#38bdf8"))
		self.user_display.pack(anchor="w", pady=(10, 0))

		tool_frame = ctk.CTkFrame(left, fg_color="transparent")
		tool_frame.pack(fill="x", padx=16, pady=(24, 8))
		ctk.CTkLabel(tool_frame, text="2.  SCAN TOOL / COMMAND  (CHECKOUT • CHECKIN • CANCEL)",
					 font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w")
		tool_row = ctk.CTkFrame(tool_frame, fg_color="transparent")
		tool_row.pack(fill="x", pady=(6, 0))
		self.tool_entry = ctk.CTkEntry(tool_row,
									   placeholder_text="Scan tool barcode or CHECKOUT / CHECKIN / CANCEL…",
									   height=42, font=ctk.CTkFont(size=16))
		self.tool_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
		self.tool_entry.bind("<Return>", lambda e: self.process_scan(self.tool_entry.get()))
		ctk.CTkButton(tool_row, text="Process", width=100, height=42,
					  command=lambda: self.process_scan(self.tool_entry.get())).pack(side="left")

		btn_row = ctk.CTkFrame(left, fg_color="transparent")
		btn_row.pack(fill="x", padx=16, pady=(20, 8))
		ctk.CTkButton(btn_row, text="⬇  CHECK OUT", height=48,
					  font=ctk.CTkFont(size=15, weight="bold"),
					  fg_color="#b45309", hover_color="#d97706",
					  command=lambda: self._manual_action("out")).pack(
			side="left", expand=True, fill="x", padx=(0, 6))
		ctk.CTkButton(btn_row, text="⬆  CHECK IN", height=48,
					  font=ctk.CTkFont(size=15, weight="bold"),
					  fg_color="#15803d", hover_color="#16a34a",
					  command=lambda: self._manual_action("in")).pack(
			side="left", expand=True, fill="x", padx=(6, 0))

		info = ctk.CTkTextbox(left, height=140, font=ctk.CTkFont(size=13))
		info.pack(fill="x", padx=16, pady=(12, 16))
		info.insert("1.0",
			"Print these command barcodes (Code 128 / Code 39):\n"
			"•  CHECKOUT  or  OUT     → next scan checks the tool OUT\n"
			"•  CHECKIN   or  IN      → next scan checks the tool IN\n"
			"•  CANCEL    or  CLEAR   → aborts and clears the current user\n\n"
			"After a successful check-out or check-in the user is automatically cleared.\n"
			"Zebra MC3300U: DataWedge IP Output → PC IP, port 9100, TCP, Remote Wedge=OFF, append ENTER.")
		info.configure(state="disabled")

		right = ctk.CTkFrame(self.tab_ops, width=340, corner_radius=12)
		right.pack(side="right", fill="y", padx=(8, 0), pady=8)
		right.pack_propagate(False)
		ctk.CTkLabel(right, text="Currently Checked Out",
					 font=ctk.CTkFont(size=15, weight="bold")).pack(pady=(16, 8))
		self.checkout_listbox = ctk.CTkTextbox(right, font=ctk.CTkFont(size=13))
		self.checkout_listbox.pack(fill="both", expand=True, padx=12, pady=(0, 12))
		self._refresh_checkout_preview()

	def _manual_action(self, action: str):
		raw = self.tool_entry.get().strip()
		if not raw:
			messagebox.showwarning("Missing Barcode", "Enter or scan a tool barcode first.")
			return
		if action == "out":
			self._do_checkout(raw)
		else:
			self._do_checkin(raw)
		self.tool_entry.delete(0, "end")

	def _refresh_checkout_preview(self):
		self.checkout_listbox.configure(state="normal")
		self.checkout_listbox.delete("1.0", "end")
		checkouts = get_current_checkouts()
		if not checkouts:
			self.checkout_listbox.insert("end", "  (none)\n")
		else:
			for t in checkouts:
				self.checkout_listbox.insert("end",
					f"• {t['name']}\n  → {t['current_user']}\n  {t['checked_out_at']}\n\n")
		self.checkout_listbox.configure(state="disabled")

	def _build_tools_tab(self):
		form = ctk.CTkFrame(self.tab_tools, corner_radius=10)
		form.pack(fill="x", padx=12, pady=12)
		ctk.CTkLabel(form, text="Add New Tool", font=ctk.CTkFont(size=15, weight="bold")).grid(
			row=0, column=0, columnspan=4, sticky="w", padx=12, pady=(12, 8))
		ctk.CTkLabel(form, text="Barcode:").grid(row=1, column=0, padx=12, pady=4, sticky="e")
		self.new_barcode = ctk.CTkEntry(form, width=160)
		self.new_barcode.grid(row=1, column=1, padx=4, pady=4)
		ctk.CTkLabel(form, text="Name:").grid(row=1, column=2, padx=12, pady=4, sticky="e")
		self.new_tool_name = ctk.CTkEntry(form, width=200)
		self.new_tool_name.grid(row=1, column=3, padx=4, pady=4)
		ctk.CTkLabel(form, text="Description:").grid(row=2, column=0, padx=12, pady=4, sticky="e")
		self.new_desc = ctk.CTkEntry(form, width=400)
		self.new_desc.grid(row=2, column=1, columnspan=3, padx=4, pady=4, sticky="ew")
		ctk.CTkButton(form, text="Add Tool", width=120, command=self._add_tool).grid(
			row=3, column=3, padx=12, pady=12, sticky="e")

		mid = ctk.CTkFrame(self.tab_tools, corner_radius=10)
		mid.pack(fill="both", expand=True, padx=12, pady=(0, 12))
		left_list = ctk.CTkFrame(mid, fg_color="transparent")
		left_list.pack(side="left", fill="both", expand=True, padx=(0, 6))
		ctk.CTkLabel(left_list, text="Registered Tools",
					 font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w", pady=(8, 4))
		self.tool_list = ctk.CTkTextbox(left_list, font=ctk.CTkFont(family="Consolas", size=13))
		self.tool_list.pack(fill="both", expand=True)
		self.tool_list.bind("<Double-Button-1>", self._on_tool_select)

		right_hist = ctk.CTkFrame(mid, width=380, corner_radius=8)
		right_hist.pack(side="right", fill="y", padx=(6, 0))
		right_hist.pack_propagate(False)
		ctk.CTkLabel(right_hist, text="Last 20 Transactions",
					 font=ctk.CTkFont(size=14, weight="bold")).pack(pady=(10, 4))
		self.history_box = ctk.CTkTextbox(right_hist, font=ctk.CTkFont(size=12))
		self.history_box.pack(fill="both", expand=True, padx=8, pady=(0, 10))
		self._refresh_tool_list()

	def _add_tool(self):
		ok, msg = add_tool(self.new_barcode.get().strip(),
						   self.new_tool_name.get().strip(),
						   self.new_desc.get().strip())
		if ok:
			self.last_action_msg.set(msg)
			self.new_barcode.delete(0, "end")
			self.new_tool_name.delete(0, "end")
			self.new_desc.delete(0, "end")
			self._refresh_tool_list()
		else:
			messagebox.showerror("Add Failed", msg)

	def _refresh_tool_list(self):
		self.tool_list.configure(state="normal")
		self.tool_list.delete("1.0", "end")
		tools = search_tools()
		self.tool_list.insert("end", f"{'BARCODE':<16} {'STATUS':<12} {'NAME'}\n" + "-" * 60 + "\n")
		for t in tools:
			status = "OUT" if t["status"] == "checked_out" else "IN"
			self.tool_list.insert("end", f"{t['barcode']:<16} {status:<12} {t['name']}\n")
		self.tool_list.configure(state="disabled")

	def _on_tool_select(self, event=None):
		try:
			index = self.tool_list.index(f"@{event.x},{event.y}")
			line = self.tool_list.get(f"{index} linestart", f"{index} lineend").strip()
			if not line or line.startswith("BARCODE") or line.startswith("-"):
				return
			self._show_history(line.split()[0])
		except Exception:
			pass

	def _show_history(self, barcode: str):
		hist = get_history(barcode)
		self.history_box.configure(state="normal")
		self.history_box.delete("1.0", "end")
		self.history_box.insert("end", f"Tool: {barcode}\n\n")
		if not hist:
			self.history_box.insert("end", "(no history yet)\n")
		else:
			for h in hist:
				arrow = "⬇ OUT" if h["action"] == "out" else "⬆ IN "
				self.history_box.insert("end", f"{h['timestamp']}  {arrow}  {h['user_name']}\n")
		self.history_box.configure(state="disabled")

	def _build_users_tab(self):
		form = ctk.CTkFrame(self.tab_users, corner_radius=10)
		form.pack(fill="x", padx=12, pady=12)
		ctk.CTkLabel(form, text="Add / Update User",
					 font=ctk.CTkFont(size=15, weight="bold")).grid(
			row=0, column=0, columnspan=4, sticky="w", padx=12, pady=(12, 8))
		ctk.CTkLabel(form, text="Name:").grid(row=1, column=0, padx=12, pady=4, sticky="e")
		self.user_name_entry = ctk.CTkEntry(form, width=220)
		self.user_name_entry.grid(row=1, column=1, padx=4, pady=4)
		ctk.CTkLabel(form, text="Phone:").grid(row=1, column=2, padx=12, pady=4, sticky="e")
		self.user_phone_entry = ctk.CTkEntry(form, width=160)
		self.user_phone_entry.grid(row=1, column=3, padx=4, pady=4)
		ctk.CTkButton(form, text="Save User", width=120, command=self._save_user).grid(
			row=2, column=3, padx=12, pady=12, sticky="e")
		list_frame = ctk.CTkFrame(self.tab_users, corner_radius=10)
		list_frame.pack(fill="both", expand=True, padx=12, pady=(0, 12))
		ctk.CTkLabel(list_frame, text="Registered Users",
					 font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w", padx=12, pady=(10, 4))
		self.user_list = ctk.CTkTextbox(list_frame, font=ctk.CTkFont(family="Consolas", size=13))
		self.user_list.pack(fill="both", expand=True, padx=12, pady=(0, 12))
		self._refresh_user_list()

	def _save_user(self):
		name = parse_cac_scan(self.user_name_entry.get())
		phone = self.user_phone_entry.get().strip()
		if not name:
			messagebox.showwarning("Missing Name", "Name is required.")
			return
		created = get_or_create_user(name, phone)
		if not created and phone:
			update_user_phone(name, phone)
		self.last_action_msg.set(f"User saved: {name}")
		self.user_name_entry.delete(0, "end")
		self.user_phone_entry.delete(0, "end")
		self._refresh_user_list()

	def _refresh_user_list(self):
		self.user_list.configure(state="normal")
		self.user_list.delete("1.0", "end")
		users = get_all_users()
		self.user_list.insert("end", f"{'NAME':<30} {'PHONE'}\n" + "-" * 50 + "\n")
		for u in users:
			self.user_list.insert("end", f"{u['name']:<30} {u['phone'] or ''}\n")
		self.user_list.configure(state="disabled")

	def _build_search_tab(self):
		top = ctk.CTkFrame(self.tab_search, corner_radius=10)
		top.pack(fill="x", padx=12, pady=12)
		ctk.CTkLabel(top, text="Filter Tools",
					 font=ctk.CTkFont(size=15, weight="bold")).pack(anchor="w", padx=12, pady=(12, 6))
		row = ctk.CTkFrame(top, fg_color="transparent")
		row.pack(fill="x", padx=12, pady=(0, 12))
		self.search_entry = ctk.CTkEntry(row, placeholder_text="Search by name, barcode, or description…", height=36)
		self.search_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
		self.search_entry.bind("<Return>", lambda e: self._do_search())
		self.status_filter = ctk.CTkOptionMenu(row, values=["All", "Available", "Checked Out"], width=140)
		self.status_filter.set("All")
		self.status_filter.pack(side="left", padx=(0, 8))
		ctk.CTkButton(row, text="Search", width=100, command=self._do_search).pack(side="left")
		self.search_results = ctk.CTkTextbox(self.tab_search, font=ctk.CTkFont(family="Consolas", size=13))
		self.search_results.pack(fill="both", expand=True, padx=12, pady=(0, 12))
		self._do_search()

	def _do_search(self):
		query = self.search_entry.get().strip()
		filt = self.status_filter.get().lower().replace(" ", "_")
		if filt == "all":
			filt = "all"
		tools = search_tools(query, filt)
		self.search_results.configure(state="normal")
		self.search_results.delete("1.0", "end")
		if not tools:
			self.search_results.insert("end", "No matching tools.\n")
		else:
			self.search_results.insert("end",
				f"{'BARCODE':<16} {'STATUS':<12} {'CURRENT USER':<22} {'NAME'}\n" + "-" * 80 + "\n")
			for t in tools:
				status = "OUT" if t["status"] == "checked_out" else "IN "
				user = t["current_user"] or "-"
				self.search_results.insert("end",
					f"{t['barcode']:<16} {status:<12} {user:<22} {t['name']}\n")
		self.search_results.configure(state="disabled")


if __name__ == "__main__":
	init_db()
	app = ToolInventoryApp()
	app.mainloop()
