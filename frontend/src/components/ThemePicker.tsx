"use client";

import { useEffect, useState } from "react";

type Theme = "system" | "light" | "dark";
export function ThemePicker() {
  const [theme, setTheme] = useState<Theme>("system");
  const [error, setError] = useState(false);
  useEffect(() => {
    try {
      const saved = localStorage.getItem("ats_theme");
      if (saved === "light" || saved === "dark") { setTheme(saved); document.documentElement.dataset.theme = saved; }
    } catch { setError(true); }
  }, []);
  return <label className="theme-picker">Theme<select aria-label="Color theme" value={theme} onChange={(event) => {
    const value = event.target.value;
    if (value !== "system" && value !== "light" && value !== "dark") return;
    setTheme(value);
    if (value === "system") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = value;
    try { localStorage.setItem("ats_theme", value); setError(false); } catch { setError(true); }
  }}><option value="system">Device</option><option value="light">Light</option><option value="dark">Dark</option></select>
    {error && <span role="status">Theme preference cannot be saved in this browser.</span>}
  </label>;
}
