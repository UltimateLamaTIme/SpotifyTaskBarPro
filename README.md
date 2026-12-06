<div align="center">

# 🎧 Spotify Taskbar Widget


[Overview](#-overview) • [Features](#-features) • [Installation](#-installation) • [Shortcuts & Controls](#%EF%B8%8F-shortcuts--controls) • [FAQ](#-faq)

<br>

</div>

---

## 🌟 Overview

Tired of alt-tabbing out of your game or workflow just to skip a song, check the lyrics, or see what's playing? **Spotify Taskbar Widget** is a native, ultra-lightweight desktop mini-player designed to stay seamlessly visible without cluttering your screen or eating your memory.

| Metric | Standard Desktop Apps (Electron) | **Spotify Taskbar Widget** |
| :--- | :--- | :--- |
| **Memory (RAM)** | ~150 MB – 400 MB | **~8 MB** 🚀 |
| **Controls** | Fixed window, heavy UI | **Instant compact modes (`Alt + N`) & Collapsible buttons** |
| **Physics & Feel** | Static dragging | **60 FPS Momentum throw physics & edge bounce** |

---

## ✨ Features

- **🪶 Featherlight Memory Footprint (~8 MB RAM):** Built with pure native Python & Qt—zero Chromium or Electron bloat. Unused memory pages are continuously released via Windows kernel working set trimming.
- **🎵 Live Synchronized Lyrics:** Click the **Menu (•••)** button to open the dark obsidian glass lyrics viewer. Features authentic Spotify deep navy aesthetics, smooth auto-scrolling, and glowing active line highlights synchronized to the music.
- **🎯 60 FPS Momentum Physics:** Drag and throw the player across the screen with fluid momentum physics. It gently bounces off display borders and remembers its exact release position.
- **🎛️ Dual-Stage Compact Mode (`Alt + N`):**
  - Press **Alt + N** anywhere (even inside games) to shrink into a compact player with playback buttons on the left and album art on the right.
  - **Collapsible Controls Arrow (❮ / ❯):** Click the subtle chevron arrow to slide the media buttons away into an ultra-discrete `58 × 58` circular album art badge, and click it again to slide them back!
- **⏱️ Live Timeline Seek & Hover Tooltip:** Hover anywhere along the bottom progress bar to preview exact timestamps (`mm:ss / mm:ss`) in 60 FPS and click to seek playback instantly.
- **🌈 Dynamic Album Accent Colors:** Automatically samples dominant colors from the current album art with 0ms lag, dynamically tinting the seek bar, glow rim, and UI highlights.
- **🔊 Volume Wheel & HUD Feedback:** Scroll your mouse wheel anywhere over the widget or click the `-` / `+` buttons to adjust Spotify volume in 5% increments with an on-screen toast.
- **🎮 Topmost Lock (Over Games & Fullscreen):** Enforced via Win32 `SetWindowPos` to ensure uninterrupted visibility over borderless fullscreen games, browsers, and creative software.
- **👻 Ghost / Transparency Mode:** Toggle semi-transparency with a single click to blend the widget seamlessly into your wallpaper or taskbar.

---

## 📸 Screenshots

<div align="center">
  <table>
    <tr>
      <td align="center"><b>Transparent Mode</b></td>
    </tr>
    <tr>
      <td><img src="png.webp" width="400"/></td>
    </tr>
  </table>
</div>

---

## 🚀 Installation

**Windows** ? Run `Setup.bat` from the repository. For phone playback, open the widget's **???** menu and select **Phone mode: Off** to turn it on.

**macOS** ? From the repository folder, run these commands with Python 3 installed. For subsequent launches, run the last command.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r app/requirements.txt
.venv/bin/python app/spotify_bar.py
```

### Connect your iPhone or another Spotify device

1. Open your app in the [Spotify developer dashboard](https://developer.spotify.com/dashboard), or create a Web API app. Register `http://127.0.0.1:8888/callback` as its redirect URI and copy the Client ID.
2. On Windows, enabling Phone mode prompts for the Client ID. On Mac, open **??? ? Spotify sign-in**. Enter the ID and authorize the same Spotify account you use on your phone.
3. Start a song on your phone. You can close Spotify on the laptop and keep the widget running. The widget follows the account's active player, including when you switch devices from Spotify.
4. For Bluetooth headphones, a speaker, or a car stereo, pair it with the device playing Spotify and select it there as the audio output. Use the widget volume buttons or mouse wheel when Spotify reports that the active device supports volume control. Otherwise use the device or accessory.

The widget saves the Client ID and Spotify sign-in locally and refreshes the sign-in automatically. Spotify may require you to sign in again if access is revoked or expires.



---

## ⌨️ Shortcuts & Controls

| Shortcut / Button | Action |
| :--- | :--- |
| <kbd>Alt</kbd> + <kbd>N</kbd> | Shrink to Compact Player / Expand Full Bar (Global hotkey) |
| **Album artwork** | Toggle spinning artwork-only mode |
| **Arrow** | Toggle the compact player with song title, artist, and playback controls |
| **Left Click + Drag & Throw** | **60 FPS Momentum Physics Glide** |
| **••• (Menu Button)** | Open Live Synchronized Lyrics Viewer |
| **Progress Bar Hover** | Live Time Preview Tooltip (`mm:ss / mm:ss`) & Seek |
| **Compact ❮ / ❯ Arrow** | Smoothly hide/show media controls in compact mode |
| **Volume slider / mouse wheel** | Adjust the active playback device volume when supported |
| **◐ Button** | Toggle Ghost / Transparency Mode |
| **– Button** | Collapse / Compact Mode |
| **✕ Button** | Quit Application Completely |

---

## ❓ FAQ

<details>
<summary><b>Does it require Spotify Premium or API tokens?</b></summary>
<br>
Local Windows playback works with a Free or Premium account without signing in to the widget. Phone mode and macOS use Spotify account authorization. Spotify requires Premium for remote playback commands.
</details>

<details>
<summary><b>How does it use only ~8MB of RAM?</b></summary>
<br>
</details>

<details>
<summary><b>Does it work while playing games in fullscreen?</b></summary>
<br>
Yes! The player uses native Windows <code>SetWindowPos(HWND_TOPMOST)</code> enforcement, allowing it to stay floating smoothly over borderless windowed games, movies, and fullscreen software.
</details>

---

## 🤝 Contributing & Support

If you enjoy this widget, please consider giving it a ⭐ on GitHub!  
Found a bug or have a suggestion? Feel free to open an [**Issue**](https://github.com/issues).

<div align="center">
  <sub>Licensed under the <a href="LICENSE">MIT License</a>.</sub>
</div>
