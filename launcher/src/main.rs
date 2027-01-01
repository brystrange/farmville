#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::collections::HashSet;
use std::env;
use std::fs::{self, File};
use std::io::{self, Cursor};
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicIsize, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use eframe::egui::{
    self, Color32, CornerRadius, FontId, RichText, Sense, Stroke, TextureHandle, Vec2,
};
use raw_window_handle::{HasWindowHandle, RawWindowHandle};
use serde::{Deserialize, Serialize};
use windows_sys::Win32::Foundation::{BOOL, HWND, LPARAM, POINT, RECT};
use windows_sys::Win32::Graphics::Gdi::ClientToScreen;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetClassNameW, GetClientRect, GetWindowLongPtrW, GetWindowTextW,
    GetWindowThreadProcessId,
    IsIconic, IsWindow, IsWindowVisible, PostMessageW, SetForegroundWindow, SetParent,
    SetWindowLongPtrW, SetWindowPos, ShowWindow, GWLP_HWNDPARENT, GWL_EXSTYLE, GWL_STYLE,
    SWP_ASYNCWINDOWPOS, SWP_FRAMECHANGED, SWP_NOACTIVATE, SWP_NOZORDER, SWP_SHOWWINDOW, SW_HIDE,
    SW_RESTORE, SW_SHOW, SW_SHOWNA, WM_CLOSE, WS_BORDER, WS_CAPTION, WS_CHILD, WS_CLIPCHILDREN,
    WS_CLIPSIBLINGS, WS_DLGFRAME, WS_EX_APPWINDOW, WS_EX_CLIENTEDGE, WS_EX_DLGMODALFRAME,
    WS_EX_TOOLWINDOW, WS_EX_WINDOWEDGE, WS_MAXIMIZEBOX, WS_MINIMIZEBOX, WS_OVERLAPPEDWINDOW,
    WS_POPUP, WS_SYSMENU, WS_THICKFRAME, WS_VISIBLE,
};

const EMBEDDED_GAMES_JSON: &str = include_str!("../games.json");
const EMBEDDED_FV_LOGO: &[u8] = include_bytes!("../assets/farmville_logo.jpg");
const EMBEDDED_FV_ICON: &[u8] = include_bytes!("../assets/farmville_icon.png");
const EMBEDDED_ICON: &[u8] = include_bytes!("../assets/icon.ico");
const EMBEDDED_RUNTIME_ZIP: &[u8] = include_bytes!("../assets/runtime_bundle.zip");
const LAUNCHER_USER_AGENT: &str = "fbclassicHub/1.0 (Basilisk)";
const TOP_BAR_HEIGHT_LOGICAL: f32 = 46.0;

// 2009 Classic Light Palette
const BG_PAGE: Color32 = Color32::from_rgb(233, 235, 238); // #e9ebee
const BG_CARD: Color32 = Color32::from_rgb(255, 255, 255); // #ffffff
const BG_HEADER_LIGHT: Color32 = Color32::from_rgb(236, 239, 245); // #eceff5
const FB_BLUE: Color32 = Color32::from_rgb(59, 89, 152); // #3b5998
const FB_BLUE_BTN: Color32 = Color32::from_rgb(91, 116, 168); // #5b74a8
const FB_BLUE_DARK: Color32 = Color32::from_rgb(29, 64, 136); // #1d4088
const FB_GREEN: Color32 = Color32::from_rgb(91, 154, 61); // #5b9a3d
const BORDER_BLUE: Color32 = Color32::from_rgb(189, 199, 216); // #bdc7d8
const BORDER_SUBTLE: Color32 = Color32::from_rgb(216, 223, 234); // #d8dfea
const TEXT_DARK: Color32 = Color32::from_rgb(28, 42, 72); // #1c2a48
const TEXT_BODY: Color32 = Color32::from_rgb(51, 51, 51); // #333333
const TEXT_MUTED: Color32 = Color32::from_rgb(102, 102, 102); // #666666

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Catalog {
    app_title: String,
    games: Vec<GameEntry>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct GameEntry {
    id: String,
    name: String,
    tagline: String,
    genre: String,
    year: String,
    url: String,
    #[serde(default)]
    local_url: String,
    #[serde(default = "default_accent")]
    accent_rgb: [u8; 3],
    #[serde(default)]
    featured: bool,
    #[serde(default)]
    enabled: bool,
}

fn default_accent() -> [u8; 3] {
    [91, 154, 61]
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ServerState {
    Checking,
    OnlineRemote,
    OnlineLocal,
    Offline,
}

#[derive(Debug, Clone)]
enum RuntimeState {
    Extracting(f32),
    Ready(PathBuf),
    Failed(String),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct UserSummary {
    uid: String,
    email: String,
    farm_name: String,
    xp: i64,
    level: i64,
    gold: i64,
    cash: i64,
    #[serde(default)]
    is_moderator: bool,
    #[serde(default)]
    avatar_url: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct SavedSession {
    token: String,
    user: UserSummary,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AuthTab {
    SignIn,
    Register,
    Recover,
}

#[derive(Debug)]
enum AuthActionResult {
    LoggedIn(SavedSession),
    Notice(String),
    Error {
        msg: String,
        needs_verification: bool,
        email: String,
    },
    SessionInvalid,
}

struct DockSyncShared {
    rust_hwnd: AtomicIsize,
    basilisk_hwnd: AtomicIsize,
    top_bar_px: AtomicI32,
    docked: AtomicBool,
    alive: AtomicBool,
}

struct RunningGame {
    game: GameEntry,
    active_url: String,
    child: Option<Child>,
    spawned_pid: u32,
    pre_existing_windows: HashSet<HWND>,
    basilisk_hwnd: Option<HWND>,
    docked: bool,
    launched_at: Instant,
}

struct ClassicHubApp {
    base_dir: PathBuf,
    catalog: Catalog,
    fv_logo_tex: Option<TextureHandle>,
    fv_icon_tex: Option<TextureHandle>,
    server_state: Arc<Mutex<ServerState>>,
    runtime_state: Arc<Mutex<RuntimeState>>,
    dock_sync: Arc<DockSyncShared>,
    pending_launch: Option<(GameEntry, Option<String>)>,
    status_msg: Option<(String, bool)>,
    running: Option<RunningGame>,
    rust_hwnd: Option<HWND>,
    search_filter: String,

    session: Option<SavedSession>,
    auth_tab: AuthTab,
    auth_busy: bool,
    auth_rx: Option<mpsc::Receiver<AuthActionResult>>,
    avatar_tex: Option<TextureHandle>,
    avatar_loaded_url: Option<String>,
    avatar_rx: Option<mpsc::Receiver<Result<(String, Vec<u8>), String>>>,
    avatar_upload_rx: Option<mpsc::Receiver<Result<String, String>>>,
    auth_notice: Option<String>,
    auth_error: Option<String>,
    unverified_email: Option<String>,

    login_email: String,
    login_password: String,
    reg_email: String,
    reg_farm_name: String,
    reg_password: String,
    reg_confirm: String,
    recover_email: String,
    recover_farm_name: String,
}

impl ClassicHubApp {
    fn new(cc: &eframe::CreationContext<'_>) -> Self {
        configure_visuals(&cc.egui_ctx);

        let base_dir = env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(|d| d.to_path_buf()))
            .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

        let catalog = load_catalog(&base_dir);
        let fv_logo_tex = load_logo_texture(&cc.egui_ctx);
        let fv_icon_tex = load_texture_from_bytes(&cc.egui_ctx, "farmville_icon", EMBEDDED_FV_ICON);

        let server_state = Arc::new(Mutex::new(ServerState::Checking));
        let (remote_url, local_url) = catalog
            .games
            .iter()
            .find(|g| g.enabled && (!g.url.is_empty() || !g.local_url.is_empty()))
            .map(|g| (g.url.clone(), g.local_url.clone()))
            .unwrap_or_default();

        spawn_health_check(
            remote_url.clone(),
            local_url.clone(),
            Arc::clone(&server_state),
            cc.egui_ctx.clone(),
        );

        let local_rt = base_dir.join("runtime");
        let appdata_rt = appdata_runtime_dir();

        let runtime_state = if local_rt.join("basilisk").join("basilisk.exe").exists() {
            Arc::new(Mutex::new(RuntimeState::Ready(local_rt)))
        } else if appdata_rt.join("basilisk").join("basilisk.exe").exists() {
            Arc::new(Mutex::new(RuntimeState::Ready(appdata_rt)))
        } else {
            let st = Arc::new(Mutex::new(RuntimeState::Extracting(0.0)));
            spawn_runtime_extraction(appdata_rt, Arc::clone(&st), cc.egui_ctx.clone());
            st
        };

        let dock_sync = Arc::new(DockSyncShared {
            rust_hwnd: AtomicIsize::new(0),
            basilisk_hwnd: AtomicIsize::new(0),
            top_bar_px: AtomicI32::new(TOP_BAR_HEIGHT_LOGICAL as i32),
            docked: AtomicBool::new(true),
            alive: AtomicBool::new(true),
        });
        spawn_dock_tracker_thread(Arc::clone(&dock_sync));

        let saved_session = load_saved_session();
        let mut auth_rx = None;
        if let Some(sess) = &saved_session {
            auth_rx = Some(spawn_session_refresh(
                remote_url,
                local_url,
                sess.token.clone(),
                cc.egui_ctx.clone(),
            ));
        }

        Self {
            base_dir,
            catalog,
            fv_logo_tex,
            fv_icon_tex,
            server_state,
            runtime_state,
            dock_sync,
            pending_launch: None,
            status_msg: None,
            running: None,
            rust_hwnd: None,
            search_filter: String::new(),

            session: saved_session,
            auth_tab: AuthTab::SignIn,
            auth_busy: false,
            auth_rx,
            avatar_tex: None,
            avatar_loaded_url: None,
            avatar_rx: None,
            avatar_upload_rx: None,
            auth_notice: None,
            auth_error: None,
            unverified_email: None,

            login_email: String::new(),
            login_password: String::new(),
            reg_email: String::new(),
            reg_farm_name: String::new(),
            reg_password: String::new(),
            reg_confirm: String::new(),
            recover_email: String::new(),
            recover_farm_name: String::new(),
        }
    }

    fn active_api_bases(&self) -> (String, String) {
        self.catalog
            .games
            .iter()
            .find(|g| g.enabled && (!g.url.is_empty() || !g.local_url.is_empty()))
            .map(|g| (g.url.clone(), g.local_url.clone()))
            .unwrap_or_default()
    }

    fn poll_avatar_responses(&mut self, ctx: &egui::Context) {
        if let Some(rx) = &self.avatar_rx {
            if let Ok(res) = rx.try_recv() {
                self.avatar_rx = None;
                if let Ok((url, bytes)) = res {
                    if let Ok(img) = image::load_from_memory(&bytes) {
                        let rgba = img.to_rgba8();
                        let size = [rgba.width() as usize, rgba.height() as usize];
                        let color_img = egui::ColorImage::from_rgba_unmultiplied(size, rgba.as_raw());
                        self.avatar_tex = Some(ctx.load_texture(
                            "user_avatar",
                            color_img,
                            egui::TextureOptions::LINEAR,
                        ));
                    }
                    self.avatar_loaded_url = Some(url);
                }
            }
        }
        if let Some(rx) = &self.avatar_upload_rx {
            if let Ok(res) = rx.try_recv() {
                self.avatar_upload_rx = None;
                match res {
                    Ok(new_url) => {
                        if let Some(sess) = &mut self.session {
                            sess.user.avatar_url = Some(new_url);
                            save_session_to_disk(sess);
                        }
                        self.avatar_loaded_url = None;
                        self.status_msg = Some(("Avatar updated!".to_string(), false));
                    }
                    Err(err) => {
                        if err != "cancelled" {
                            self.status_msg = Some((err, true));
                        }
                    }
                }
            }
        }
    }

    fn start_avatar_fetch(&mut self, path_or_url: String, ctx: egui::Context) {
        let (remote, local) = self.active_api_bases();
        let (tx, rx) = mpsc::channel();
        self.avatar_rx = Some(rx);
        self.avatar_loaded_url = Some(path_or_url.clone());
        std::thread::spawn(move || {
            let bases = if !remote.is_empty() {
                vec![remote, local]
            } else {
                vec![local]
            };
            let agent = build_http_agent();
            for base in bases {
                if base.is_empty() {
                    continue;
                }
                let full = if path_or_url.starts_with("http") {
                    path_or_url.clone()
                } else {
                    format!("{}{}", base.trim_end_matches('/'), path_or_url)
                };
                if let Ok(resp) = agent.get(&full).call() {
                    let mut buf = Vec::new();
                    if resp.into_reader().read_to_end(&mut buf).is_ok() && !buf.is_empty() {
                        let _ = tx.send(Ok((path_or_url, buf)));
                        ctx.request_repaint();
                        return;
                    }
                }
            }
            let _ = tx.send(Err("fetch failed".to_string()));
            ctx.request_repaint();
        });
    }

    fn start_avatar_upload(&mut self, ctx: egui::Context) {
        let Some(sess) = &self.session else { return };
        let token = sess.token.clone();
        let (remote, local) = self.active_api_bases();
        let (tx, rx) = mpsc::channel();
        self.avatar_upload_rx = Some(rx);
        std::thread::spawn(move || {
            use std::os::windows::process::CommandExt;
            let ps = r#"Add-Type -AssemblyName System.Windows.Forms; $d = New-Object System.Windows.Forms.OpenFileDialog; $d.Filter = 'Images (*.png;*.jpg;*.jpeg)|*.png;*.jpg;*.jpeg'; $d.Title = 'Choose Profile Avatar'; if ($d.ShowDialog() -eq 'OK') { Write-Output $d.FileName }"#;
            let out = Command::new("powershell")
                .args(["-NoProfile", "-STA", "-Command", ps])
                .creation_flags(0x08000000)
                .output();
            let path_str = match out {
                Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout).trim().to_string(),
                _ => {
                    let _ = tx.send(Err("Could not open file picker.".to_string()));
                    ctx.request_repaint();
                    return;
                }
            };
            if path_str.is_empty() {
                let _ = tx.send(Err("cancelled".to_string()));
                ctx.request_repaint();
                return;
            }
            let raw = match fs::read(&path_str) {
                Ok(b) => b,
                Err(e) => {
                    let _ = tx.send(Err(format!("Failed to read image: {e}")));
                    ctx.request_repaint();
                    return;
                }
            };
            let img = match image::load_from_memory(&raw) {
                Ok(i) => i.resize_to_fill(40, 40, image::imageops::FilterType::Lanczos3),
                Err(e) => {
                    let _ = tx.send(Err(format!("Invalid image: {e}")));
                    ctx.request_repaint();
                    return;
                }
            };
            let mut png_bytes = Vec::new();
            if let Err(e) = img.write_to(&mut std::io::Cursor::new(&mut png_bytes), image::ImageFormat::Png) {
                let _ = tx.send(Err(format!("Failed to encode PNG: {e}")));
                ctx.request_repaint();
                return;
            }
            let b64 = encode_base64(&png_bytes);
            let payload = serde_json::json!({
                "image_base64": b64,
                "content_type": "image/png"
            });
            let agent = build_http_agent();
            let base = match pick_reachable_base(&agent, &remote, &local) {
                Ok(b) => b,
                Err(e) => {
                    let _ = tx.send(Err(e));
                    ctx.request_repaint();
                    return;
                }
            };
            let url = format!("{}/api/avatar", base.trim_end_matches('/'));
            match agent
                .post(&url)
                .set("Authorization", &format!("Bearer {token}"))
                .set("ngrok-skip-browser-warning", "true")
                .send_json(payload)
            {
                Ok(resp) => {
                    if let Ok(val) = resp.into_json::<serde_json::Value>() {
                        if val.get("ok").and_then(|v| v.as_bool()) == Some(true) {
                            let av = val.get("avatar_url").and_then(|v| v.as_str()).unwrap_or("").to_string();
                            let _ = tx.send(Ok(av));
                            ctx.request_repaint();
                            return;
                        }
                        let err = val.get("error").and_then(|v| v.as_str()).unwrap_or("Upload failed").to_string();
                        let _ = tx.send(Err(err));
                        ctx.request_repaint();
                        return;
                    }
                    let _ = tx.send(Err("Invalid server response.".to_string()));
                }
                Err(ureq::Error::Status(code, resp)) => {
                    let msg = resp
                        .into_json::<serde_json::Value>()
                        .ok()
                        .and_then(|v| v.get("error").and_then(|e| e.as_str()).map(|s| s.to_string()))
                        .unwrap_or_else(|| format!("Upload failed (HTTP {code})."));
                    let _ = tx.send(Err(msg));
                }
                Err(e) => {
                    let _ = tx.send(Err(format!("Upload failed: {e}")));
                }
            }
            ctx.request_repaint();
        });
    }

    fn ready_runtime_dir(&self) -> Option<PathBuf> {
        match &*self.runtime_state.lock().unwrap() {
            RuntimeState::Ready(dir) => Some(dir.clone()),
            _ => None,
        }
    }

    fn prepare_basilisk_profile(&self, runtime_dir: &Path) -> Result<(PathBuf, PathBuf), String> {
        let profile_dir = runtime_dir.join("profile");
        let chrome_dir = profile_dir.join("chrome");
        let plugins_dir = runtime_dir.join("basilisk").join("browser").join("plugins");

        fs::create_dir_all(&chrome_dir)
            .map_err(|e| format!("Failed to create Basilisk profile directory: {e}"))?;

        let user_js = format!(
            r#"// Auto-generated by fbclassic Games Hub
user_pref("plugin.state.flash", 2);
user_pref("plugins.notifyMissingFlash", false);
user_pref("dom.ipc.plugins.flash.disable-protected-mode", true);
user_pref("dom.ipc.plugins.asyncdrawing.enabled", true);
user_pref("layers.acceleration.force-enabled", true);
user_pref("gfx.direct2d.disabled", false);
user_pref("general.useragent.override", "{ua}");
user_pref("toolkit.legacyUserProfileCustomizations.stylesheets", true);
user_pref("browser.tabs.drawInTitlebar", false);
user_pref("signon.rememberSignons", false);
user_pref("signon.autofillForms", false);
user_pref("signon.generation.enabled", false);
user_pref("browser.formfill.enable", false);
user_pref("permissions.default.desktop-notification", 2);
user_pref("dom.webnotifications.enabled", false);
user_pref("network.http.max-connections", 256);
user_pref("network.http.max-persistent-connections-per-server", 32);
user_pref("network.http.max-persistent-connections-per-proxy", 32);
user_pref("network.http.max-urgent-start-excessive-connections-per-host", 16);
user_pref("browser.cache.memory.enable", true);
user_pref("browser.cache.memory.capacity", 262144);
user_pref("browser.cache.memory.max_entry_size", 51200);
user_pref("browser.cache.disk.enable", true);
user_pref("browser.cache.disk.smart_size.enabled", false);
user_pref("browser.cache.disk.capacity", 1048576);
user_pref("browser.cache.check_doc_frequency", 3);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("startup.homepage_welcome_url", "");
user_pref("startup.homepage_welcome_url.additional", "");
user_pref("browser.tabs.warnOnClose", false);
user_pref("dom.allow_scripts_to_close_windows", true);
user_pref("browser.tabs.warnOnCloseOtherTabs", false);
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("app.update.enabled", false);
user_pref("app.update.auto", false);
user_pref("extensions.update.enabled", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("datareporting.healthreport.uploadEnabled", false);
user_pref("toolkit.telemetry.enabled", false);
"#,
            ua = LAUNCHER_USER_AGENT
        );

        fs::write(profile_dir.join("user.js"), user_js)
            .map_err(|e| format!("Failed to write Basilisk user.js: {e}"))?;

        let user_chrome_css = r#"@namespace url("http://www.mozilla.org/keymaster/gatekeeper/there.is.only.xul");
#titlebar, #titlebar-content, #titlebar-buttonbox-container, #titlebar-buttonbox,
#TabsToolbar, #nav-bar, #PersonalToolbar, #toolbar-menubar, #addon-bar, #status-bar {
    display: none !important;
    visibility: collapse !important;
}
"#;
        fs::write(chrome_dir.join("userChrome.css"), user_chrome_css)
            .map_err(|e| format!("Failed to write Basilisk userChrome.css: {e}"))?;

        Ok((profile_dir, plugins_dir))
    }

    fn choose_launch_base(&self, game: &GameEntry) -> String {
        let local = game.local_url.trim().trim_end_matches('/');
        if !local.is_empty() {
            if let Ok(addr) = "127.0.0.1:5500".parse() {
                if std::net::TcpStream::connect_timeout(&addr, std::time::Duration::from_millis(80)).is_ok() {
                    return local.to_string();
                }
            }
            let state = *self.server_state.lock().unwrap();
            if state == ServerState::OnlineLocal {
                return local.to_string();
            }
        }
        if !game.url.trim().is_empty() {
            game.url.trim().trim_end_matches('/').to_string()
        } else {
            local.to_string()
        }
    }

    fn launch_game(&mut self, game: GameEntry, next_path: Option<String>) {
        let Some(runtime_dir) = self.ready_runtime_dir() else {
            self.status_msg = Some((
                format!(
                    "Finishing one-time Basilisk & Flash setup - {} will open automatically...",
                    game.name
                ),
                false,
            ));
            self.pending_launch = Some((game, next_path));
            return;
        };

        self.stop_running_game();

        let base_url = self.choose_launch_base(&game);
        if base_url.is_empty() {
            self.status_msg = Some((
                format!(
                    "{} server is not configured yet. Add its server URL in games.json to enable it.",
                    game.name
                ),
                true,
            ));
            return;
        }

        let target_url = if let Some(sess) = &self.session {
            let next_q = next_path
                .as_deref()
                .map(|p| format!("&next={p}"))
                .unwrap_or_default();
            format!("{base_url}/launcher-play?token={}{next_q}", sess.token)
        } else {
            format!("{base_url}/")
        };

        let basilisk_exe = runtime_dir.join("basilisk").join("basilisk.exe");
        if !basilisk_exe.exists() {
            self.status_msg = Some((
                format!("Basilisk executable not found at {}", basilisk_exe.display()),
                true,
            ));
            return;
        }

        let (profile_dir, plugins_dir) = match self.prepare_basilisk_profile(&runtime_dir) {
            Ok(paths) => paths,
            Err(err) => {
                self.status_msg = Some((err, true));
                return;
            }
        };

        let pre_existing_windows = enumerate_mozilla_windows()
            .into_iter()
            .map(|(h, _)| h)
            .collect();

        let mut cmd = Command::new(&basilisk_exe);
        cmd.arg("-profile")
            .arg(&profile_dir)
            .arg("-no-remote")
            .arg("-new-instance")
            .arg(&target_url);

        if plugins_dir.exists() {
            cmd.env("MOZ_PLUGIN_PATH", &plugins_dir);
        }

        match cmd.spawn() {
            Ok(child) => {
                let spawned_pid = child.id();
                self.status_msg = None;
                self.dock_sync.basilisk_hwnd.store(0, Ordering::SeqCst);
                self.dock_sync.docked.store(true, Ordering::SeqCst);
                self.running = Some(RunningGame {
                    game,
                    active_url: base_url,
                    child: Some(child),
                    spawned_pid,
                    pre_existing_windows,
                    basilisk_hwnd: None,
                    docked: true,
                    launched_at: Instant::now(),
                });
            }
            Err(e) => {
                self.status_msg = Some((format!("Failed to launch Basilisk: {e}"), true));
            }
        }
    }

    fn stop_running_game(&mut self) {
        self.dock_sync.basilisk_hwnd.store(0, Ordering::SeqCst);
        if let Some(mut run) = self.running.take() {
            if let Some(hwnd) = run.basilisk_hwnd {
                unsafe {
                    if IsWindow(hwnd) != 0 {
                        SetWindowLongPtrW(hwnd, GWLP_HWNDPARENT, 0);
                        PostMessageW(hwnd, WM_CLOSE, 0, 0);
                    }
                }
            }
            if let Some(mut child) = run.child.take() {
                thread::sleep(Duration::from_millis(120));
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }

    fn logout(&mut self) {
        self.stop_running_game();
        self.session = None;
        clear_saved_session();
        self.auth_notice = Some("You have been signed out.".to_string());
        self.auth_error = None;
        self.auth_tab = AuthTab::SignIn;
    }

    fn sync_embedded_window(&mut self, pixels_per_point: f32) {
        let Some(rust_hwnd) = self.rust_hwnd else {
            return;
        };
        let top_px = (TOP_BAR_HEIGHT_LOGICAL * pixels_per_point).round() as i32;
        self.dock_sync.top_bar_px.store(top_px, Ordering::Relaxed);

        let Some(run) = self.running.as_mut() else {
            return;
        };

        if let Some(hwnd) = run.basilisk_hwnd {
            if unsafe { IsWindow(hwnd) } == 0 {
                self.stop_running_game();
                return;
            }
            let mut title_buf = [0u16; 128];
            let title_len = unsafe { GetWindowTextW(hwnd, title_buf.as_mut_ptr(), title_buf.len() as i32) };
            if title_len > 0 {
                let title = String::from_utf16_lossy(&title_buf[..title_len as usize]);
                if title.contains("FBGameLauncher: Menu") {
                    self.stop_running_game();
                    return;
                }
            }
        } else if let Some(child) = run.child.as_mut() {
            if let Ok(Some(_)) = child.try_wait() {
                let candidate =
                    find_target_mozilla_window(run.spawned_pid, &run.pre_existing_windows);
                if candidate.is_none() && run.launched_at.elapsed() > Duration::from_secs(2) {
                    self.stop_running_game();
                    return;
                }
            }
        }

        if run.basilisk_hwnd.is_none() {
            if let Some(found_hwnd) =
                find_target_mozilla_window(run.spawned_pid, &run.pre_existing_windows)
            {
                run.basilisk_hwnd = Some(found_hwnd);
                if run.docked {
                    attach_owned_popup(found_hwnd, rust_hwnd, top_px);
                }
                self.dock_sync.docked.store(run.docked, Ordering::SeqCst);
                self.dock_sync
                    .basilisk_hwnd
                    .store(found_hwnd, Ordering::SeqCst);
            }
        }
    }

    fn toggle_dock(&mut self, pixels_per_point: f32) {
        let Some(rust_hwnd) = self.rust_hwnd else {
            return;
        };
        let Some(run) = self.running.as_mut() else {
            return;
        };
        let Some(b_hwnd) = run.basilisk_hwnd else {
            return;
        };

        run.docked = !run.docked;
        self.dock_sync.docked.store(run.docked, Ordering::SeqCst);
        let top_px = (TOP_BAR_HEIGHT_LOGICAL * pixels_per_point).round() as i32;
        if run.docked {
            attach_owned_popup(b_hwnd, rust_hwnd, top_px);
        } else {
            undock_hwnd(b_hwnd);
        }
    }

    fn poll_auth_responses(&mut self) {
        let Some(rx) = &self.auth_rx else {
            return;
        };
        if let Ok(res) = rx.try_recv() {
            self.auth_busy = false;
            self.auth_rx = None;
            match res {
                AuthActionResult::LoggedIn(sess) => {
                    save_session_to_disk(&sess);
                    self.session = Some(sess);
                    self.auth_error = None;
                    self.auth_notice = None;
                    self.unverified_email = None;
                    self.login_password.clear();
                    self.reg_password.clear();
                    self.reg_confirm.clear();
                }
                AuthActionResult::Notice(msg) => {
                    self.auth_notice = Some(msg);
                    self.auth_error = None;
                    self.unverified_email = None;
                    self.auth_tab = AuthTab::SignIn;
                }
                AuthActionResult::Error {
                    msg,
                    needs_verification,
                    email,
                } => {
                    self.auth_error = Some(msg);
                    self.auth_notice = None;
                    self.unverified_email = if needs_verification { Some(email) } else { None };
                }
                AuthActionResult::SessionInvalid => {
                    self.session = None;
                    clear_saved_session();
                }
            }
        }
    }
}

impl Drop for ClassicHubApp {
    fn drop(&mut self) {
        self.dock_sync.alive.store(false, Ordering::SeqCst);
        self.stop_running_game();
    }
}

impl eframe::App for ClassicHubApp {
    fn update(&mut self, ctx: &egui::Context, frame: &mut eframe::Frame) {
        if self.rust_hwnd.is_none() {
            if let Ok(wh) = frame.window_handle() {
                if let RawWindowHandle::Win32(h) = wh.as_raw() {
                    let hwnd = h.hwnd.get();
                    unsafe {
                        let style = GetWindowLongPtrW(hwnd, GWL_STYLE);
                        SetWindowLongPtrW(hwnd, GWL_STYLE, style | (WS_CLIPCHILDREN as isize));
                    }
                    self.rust_hwnd = Some(hwnd);
                    self.dock_sync.rust_hwnd.store(hwnd, Ordering::SeqCst);
                }
            }
        }

        self.poll_auth_responses();
        self.poll_avatar_responses(ctx);

        if self.pending_launch.is_some() && self.ready_runtime_dir().is_some() {
            if let Some((g, next_p)) = self.pending_launch.take() {
                self.launch_game(g, next_p);
            }
        }

        if self.running.is_some() {
            self.sync_embedded_window(ctx.pixels_per_point());
            ctx.request_repaint_after(Duration::from_millis(120));
        }

        if self.session.is_none() {
            self.render_auth_view(ctx);
        } else if self.running.is_some() {
            self.render_ingame_view(ctx);
        } else {
            self.render_menu_view(ctx);
        }
    }
}

impl ClassicHubApp {
    fn render_auth_view(&mut self, ctx: &egui::Context) {
        egui::TopBottomPanel::top("auth_header")
            .exact_height(48.0)
            .frame(
                egui::Frame::NONE
                    .fill(FB_BLUE)
                    .inner_margin(egui::Margin::symmetric(20, 8))
                    .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK)),
            )
            .show(ctx, |ui| {
                ui.horizontal_centered(|ui| {
                    ui.label(
                        RichText::new("fbclassic")
                            .size(19.0)
                            .strong()
                            .color(Color32::WHITE),
                    );
                    ui.add_space(10.0);
                    ui.label(
                        RichText::new("Classic Social Games Hub (2009)")
                            .size(12.0)
                            .color(Color32::from_rgb(216, 223, 234)),
                    );
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        self.render_server_pill(ui);
                        ui.add_space(6.0);
                        if ui
                            .add(
                                egui::Button::new(
                                    RichText::new("Reload")
                                        .size(11.5)
                                        .strong()
                                        .color(Color32::WHITE),
                                )
                                .fill(FB_BLUE_BTN)
                                .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK))
                                .corner_radius(CornerRadius::same(3)),
                            )
                            .clicked()
                        {
                            let (remote, local) = self.active_api_bases();
                            *self.server_state.lock().unwrap() = ServerState::Checking;
                            spawn_health_check(
                                remote,
                                local,
                                Arc::clone(&self.server_state),
                                ctx.clone(),
                            );
                        }
                    });
                });
            });

        egui::TopBottomPanel::bottom("auth_footer")
            .exact_height(30.0)
            .frame(
                egui::Frame::NONE
                    .fill(BG_HEADER_LIGHT)
                    .inner_margin(egui::Margin::symmetric(20, 6))
                    .stroke(Stroke::new(1.0_f32, BORDER_BLUE)),
            )
            .show(ctx, |ui| {
                self.render_runtime_footer(ui);
            });

        egui::CentralPanel::default()
            .frame(egui::Frame::NONE.fill(Color32::from_rgb(242, 244, 247)))
            .show(ctx, |ui| {
                egui::ScrollArea::vertical().show(ui, |ui| {
                    ui.add_space(48.0);
                    ui.vertical_centered(|ui| {
                        ui.label(
                            RichText::new("fbclassic Games Hub")
                                .size(22.0)
                                .strong()
                                .color(Color32::from_rgb(28, 42, 72)),
                        );
                        ui.add_space(4.0);
                        ui.label(
                            RichText::new("Sign in once to play all games in the Hub")
                                .size(12.5)
                                .color(Color32::from_rgb(102, 102, 102)),
                        );
                        ui.add_space(18.0);

                        egui::Frame::NONE
                            .fill(Color32::WHITE)
                            .stroke(Stroke::new(1.0_f32, Color32::from_rgb(216, 223, 234)))
                            .corner_radius(CornerRadius::same(8))
                            .inner_margin(egui::Margin::symmetric(28, 24))
                            .show(ui, |ui| {
                                ui.set_width(380.0);

                                // Soft rounded tabs matching screenshot
                                ui.horizontal(|ui| {
                                    ui.spacing_mut().item_spacing.x = 6.0;
                                    let tab_btn = |ui: &mut egui::Ui, label: &str, active: bool| {
                                        let bg = if active {
                                            Color32::from_rgb(231, 243, 255) // #e7f3ff
                                        } else {
                                            Color32::from_rgb(240, 242, 245) // #f0f2f5
                                        };
                                        let fg = if active {
                                            Color32::from_rgb(24, 119, 242) // #1877f2
                                        } else {
                                            Color32::from_rgb(85, 85, 85) // #555555
                                        };
                                        ui.add(
                                            egui::Button::new(
                                                RichText::new(label)
                                                    .size(12.5)
                                                    .strong()
                                                    .color(fg),
                                            )
                                            .fill(bg)
                                            .stroke(Stroke::NONE)
                                            .min_size(Vec2::new(122.0, 32.0))
                                            .corner_radius(CornerRadius::same(4)),
                                        )
                                    };
                                    if tab_btn(ui, "Sign In", self.auth_tab == AuthTab::SignIn)
                                        .clicked()
                                    {
                                        self.auth_tab = AuthTab::SignIn;
                                        self.auth_error = None;
                                    }
                                    if tab_btn(
                                        ui,
                                        "Create Account",
                                        self.auth_tab == AuthTab::Register,
                                    )
                                    .clicked()
                                    {
                                        self.auth_tab = AuthTab::Register;
                                        self.auth_error = None;
                                    }
                                    if tab_btn(ui, "Recover", self.auth_tab == AuthTab::Recover)
                                        .clicked()
                                    {
                                        self.auth_tab = AuthTab::Recover;
                                        self.auth_error = None;
                                    }
                                });

                                ui.add_space(12.0);

                                if let Some(notice) = &self.auth_notice {
                                    egui::Frame::NONE
                                        .fill(Color32::from_rgb(231, 243, 255))
                                        .stroke(Stroke::new(
                                            1.0_f32,
                                            Color32::from_rgb(182, 212, 254),
                                        ))
                                        .corner_radius(CornerRadius::same(5))
                                        .inner_margin(egui::Margin::symmetric(10, 8))
                                        .show(ui, |ui| {
                                            ui.label(
                                                RichText::new(notice)
                                                    .size(12.0)
                                                    .strong()
                                                    .color(Color32::from_rgb(28, 77, 141)),
                                            );
                                        });
                                    ui.add_space(10.0);
                                }

                                if let Some(err) = &self.auth_error {
                                    egui::Frame::NONE
                                        .fill(Color32::from_rgb(253, 232, 232))
                                        .stroke(Stroke::new(
                                            1.0_f32,
                                            Color32::from_rgb(224, 93, 93),
                                        ))
                                        .corner_radius(CornerRadius::same(5))
                                        .inner_margin(egui::Margin::symmetric(10, 8))
                                        .show(ui, |ui| {
                                            ui.label(
                                                RichText::new(err)
                                                    .size(12.0)
                                                    .strong()
                                                    .color(Color32::from_rgb(176, 0, 32)),
                                            );
                                        });
                                    ui.add_space(10.0);
                                }

                                match self.auth_tab {
                                    AuthTab::SignIn => self.render_signin_form(ui, ctx),
                                    AuthTab::Register => self.render_register_form(ui, ctx),
                                    AuthTab::Recover => self.render_recover_form(ui, ctx),
                                }
                            });
                    });
                    ui.add_space(24.0);
                });
            });
    }

    fn render_signin_form(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        ui.add(
            egui::TextEdit::singleline(&mut self.login_email)
                .hint_text("Email address")
                .margin(Vec2::new(10.0, 9.0))
                .desired_width(f32::INFINITY),
        );
        ui.add_space(10.0);
        let pw_resp = ui.add(
            egui::TextEdit::singleline(&mut self.login_password)
                .hint_text("Password")
                .password(true)
                .margin(Vec2::new(10.0, 9.0))
                .desired_width(f32::INFINITY),
        );
        let enter_pressed =
            pw_resp.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter));

        ui.add_space(12.0);
        let submit = ui.add_enabled(
            !self.auth_busy,
            egui::Button::new(
                RichText::new(if self.auth_busy {
                    "Signing in..."
                } else {
                    "Sign In"
                })
                .size(14.0)
                .strong()
                .color(Color32::WHITE),
            )
            .fill(FB_BLUE)
            .stroke(Stroke::NONE)
            .min_size(Vec2::new(380.0, 36.0))
            .corner_radius(CornerRadius::same(5)),
        );

        if (submit.clicked() || enter_pressed) && !self.auth_busy {
            let (remote, local) = self.active_api_bases();
            let payload = serde_json::json!({
                "email": self.login_email.trim(),
                "password": self.login_password,
            });
            self.auth_busy = true;
            self.auth_rx = Some(spawn_auth_post(
                remote,
                local,
                "/api/login",
                payload,
                ctx.clone(),
            ));
        }

        ui.add_space(10.0);
        ui.horizontal(|ui| {
            let link_col = Color32::from_rgb(24, 119, 242);
            if ui
                .add(egui::Label::new(RichText::new("Forgot password?").size(12.0).color(link_col)).sense(Sense::click()))
                .on_hover_cursor(egui::CursorIcon::PointingHand)
                .clicked()
            {
                self.auth_tab = AuthTab::Recover;
                self.auth_error = None;
            }
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui
                    .add(egui::Label::new(RichText::new("Forgot email?").size(12.0).color(link_col)).sense(Sense::click()))
                    .on_hover_cursor(egui::CursorIcon::PointingHand)
                    .clicked()
                {
                    self.auth_tab = AuthTab::Recover;
                    self.auth_error = None;
                }
            });
        });

        if let Some(email) = self.unverified_email.clone() {
            ui.add_space(8.0);
            if ui
                .add_enabled(
                    !self.auth_busy,
                    egui::Button::new(
                        RichText::new("Resend Verification Email")
                            .size(12.5)
                            .strong()
                            .color(TEXT_BODY),
                    )
                    .fill(Color32::from_rgb(240, 242, 245))
                    .stroke(Stroke::new(1.0_f32, Color32::from_rgb(204, 208, 213)))
                    .min_size(Vec2::new(380.0, 32.0))
                    .corner_radius(CornerRadius::same(5)),
                )
                .clicked()
            {
                let (remote, local) = self.active_api_bases();
                self.auth_busy = true;
                self.auth_rx = Some(spawn_auth_post(
                    remote,
                    local,
                    "/api/resend-verification",
                    serde_json::json!({ "email": email }),
                    ctx.clone(),
                ));
            }
        }
    }

    fn render_register_form(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        ui.add(
            egui::TextEdit::singleline(&mut self.reg_email)
                .hint_text("Email address")
                .margin(Vec2::new(10.0, 9.0))
                .desired_width(f32::INFINITY),
        );
        ui.add_space(10.0);
        ui.add(
            egui::TextEdit::singleline(&mut self.reg_farm_name)
                .hint_text("Player / Farm Name")
                .margin(Vec2::new(10.0, 9.0))
                .desired_width(f32::INFINITY),
        );
        ui.add_space(10.0);
        ui.add(
            egui::TextEdit::singleline(&mut self.reg_password)
                .hint_text("Password (4+ characters)")
                .password(true)
                .margin(Vec2::new(10.0, 9.0))
                .desired_width(f32::INFINITY),
        );
        ui.add_space(10.0);
        ui.add(
            egui::TextEdit::singleline(&mut self.reg_confirm)
                .hint_text("Confirm Password")
                .password(true)
                .margin(Vec2::new(10.0, 9.0))
                .desired_width(f32::INFINITY),
        );
        ui.add_space(12.0);

        if ui
            .add_enabled(
                !self.auth_busy,
                egui::Button::new(
                    RichText::new(if self.auth_busy {
                        "Creating Account..."
                    } else {
                        "Create Account"
                    })
                    .size(14.0)
                    .strong()
                    .color(Color32::WHITE),
                )
                .fill(FB_BLUE)
                .stroke(Stroke::NONE)
                .min_size(Vec2::new(380.0, 36.0))
                .corner_radius(CornerRadius::same(5)),
            )
            .clicked()
        {
            let (remote, local) = self.active_api_bases();
            let payload = serde_json::json!({
                "email": self.reg_email.trim(),
                "username": self.reg_farm_name.trim(),
                "password": self.reg_password,
                "confirm_password": self.reg_confirm,
            });
            self.auth_busy = true;
            self.auth_rx = Some(spawn_auth_post(
                remote,
                local,
                "/api/register",
                payload,
                ctx.clone(),
            ));
        }
    }

    fn render_recover_form(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        ui.label(
            RichText::new("Forgot Password")
                .size(12.0)
                .strong()
                .color(TEXT_DARK),
        );
        ui.add_space(6.0);
        ui.add(
            egui::TextEdit::singleline(&mut self.recover_email)
                .hint_text("Enter your account email")
                .margin(Vec2::new(10.0, 9.0))
                .desired_width(f32::INFINITY),
        );
        ui.add_space(8.0);
        if ui
            .add_enabled(
                !self.auth_busy,
                egui::Button::new(
                    RichText::new("Email Password Reset Link")
                        .size(13.0)
                        .strong()
                        .color(TEXT_BODY),
                )
                .fill(Color32::from_rgb(240, 242, 245))
                .stroke(Stroke::new(1.0_f32, Color32::from_rgb(204, 208, 213)))
                .min_size(Vec2::new(380.0, 34.0))
                .corner_radius(CornerRadius::same(5)),
            )
            .clicked()
        {
            let (remote, local) = self.active_api_bases();
            self.auth_busy = true;
            self.auth_rx = Some(spawn_auth_post(
                remote,
                local,
                "/api/forgot-password",
                serde_json::json!({ "email": self.recover_email.trim() }),
                ctx.clone(),
            ));
        }

        ui.add_space(16.0);
        ui.label(
            RichText::new("Forgot Email Address")
                .size(12.0)
                .strong()
                .color(TEXT_DARK),
        );
        ui.add_space(6.0);
        ui.add(
            egui::TextEdit::singleline(&mut self.recover_farm_name)
                .hint_text("Enter your Player / Farm Name")
                .margin(Vec2::new(10.0, 9.0))
                .desired_width(f32::INFINITY),
        );
        ui.add_space(8.0);
        if ui
            .add_enabled(
                !self.auth_busy,
                egui::Button::new(
                    RichText::new("Email My Registered Address")
                        .size(13.0)
                        .strong()
                        .color(TEXT_BODY),
                )
                .fill(Color32::from_rgb(240, 242, 245))
                .stroke(Stroke::new(1.0_f32, Color32::from_rgb(204, 208, 213)))
                .min_size(Vec2::new(380.0, 34.0))
                .corner_radius(CornerRadius::same(5)),
            )
            .clicked()
        {
            let (remote, local) = self.active_api_bases();
            self.auth_busy = true;
            self.auth_rx = Some(spawn_auth_post(
                remote,
                local,
                "/api/forgot-email",
                serde_json::json!({ "farm_name": self.recover_farm_name.trim() }),
                ctx.clone(),
            ));
        }
    }

    fn render_server_pill(&self, ui: &mut egui::Ui) {
        let state = *self.server_state.lock().unwrap();
        let (dot_color, status_text) = match state {
            ServerState::Checking => (
                Color32::from_rgb(234, 179, 8),
                "Checking Hub Server...",
            ),
            ServerState::OnlineRemote => (Color32::from_rgb(74, 222, 128), "Hub Online"),
            ServerState::OnlineLocal => (Color32::from_rgb(74, 222, 128), "Hub Local Server"),
            ServerState::Offline => (Color32::from_rgb(248, 113, 113), "Server Offline"),
        };

        egui::Frame::NONE
            .fill(Color32::from_rgb(41, 68, 126))
            .corner_radius(CornerRadius::same(3))
            .inner_margin(egui::Margin::symmetric(10, 4))
            .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    draw_status_dot(ui, dot_color);
                    ui.add_space(4.0);
                    ui.label(
                        RichText::new(status_text)
                            .size(11.5)
                            .strong()
                            .color(Color32::WHITE),
                    );
                });
            });
    }

    fn render_runtime_footer(&self, ui: &mut egui::Ui) {
        ui.horizontal_centered(|ui| {
            let rt_guard = self.runtime_state.lock().unwrap().clone();
            match rt_guard {
                RuntimeState::Ready(_) => {
                    ui.label(
                        RichText::new("fbclassic Games Hub  |  Built-in Basilisk 64-bit + Adobe Flash Player 32.0.0.371 (NPAPI)")
                            .size(11.0)
                            .color(TEXT_MUTED),
                    );
                }
                RuntimeState::Extracting(pct) => {
                    ui.spinner();
                    ui.add_space(6.0);
                    ui.label(
                        RichText::new(format!(
                            "First-time setup: Unpacking built-in Basilisk & Flash Player ({:.0}%)...",
                            pct * 100.0
                        ))
                        .size(11.0)
                        .color(TEXT_DARK),
                    );
                }
                RuntimeState::Failed(err) => {
                    ui.label(
                        RichText::new(format!("Runtime error: {err}"))
                            .size(11.0)
                            .color(Color32::from_rgb(185, 28, 28)),
                    );
                }
            }
        });
    }

    fn render_ingame_view(&mut self, ctx: &egui::Context) {
        let mut go_back = false;
        let mut restart_game: Option<GameEntry> = None;
        let mut toggle_dock = false;

        let (game_name, is_docked, has_hwnd, active_url, game_clone) = {
            let run = self.running.as_ref().unwrap();
            (
                run.game.name.clone(),
                run.docked,
                run.basilisk_hwnd.is_some(),
                run.active_url.clone(),
                run.game.clone(),
            )
        };

        egui::TopBottomPanel::top("ingame_top_bar")
            .exact_height(TOP_BAR_HEIGHT_LOGICAL)
            .frame(
                egui::Frame::NONE
                    .fill(FB_BLUE)
                    .inner_margin(egui::Margin::symmetric(14, 7))
                    .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK)),
            )
            .show(ctx, |ui| {
                ui.horizontal_centered(|ui| {
                    let back_btn = egui::Button::new(
                        RichText::new("  < Menu  ")
                            .size(12.5)
                            .strong()
                            .color(Color32::WHITE),
                    )
                    .fill(FB_BLUE_BTN)
                    .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK))
                    .corner_radius(CornerRadius::same(3));

                    if ui.add(back_btn).clicked() {
                        go_back = true;
                    }

                    ui.add_space(12.0);
                    draw_status_dot(ui, Color32::from_rgb(74, 222, 128));
                    ui.add_space(4.0);
                    ui.label(
                        RichText::new(format!("Playing: {game_name}"))
                            .size(14.0)
                            .strong()
                            .color(Color32::WHITE),
                    );
                    ui.label(
                        RichText::new(" (Basilisk + Flash)")
                            .size(11.5)
                            .color(Color32::from_rgb(216, 223, 234)),
                    );

                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        let dock_label = if is_docked {
                            "  Pop Out Window  "
                        } else {
                            "  Dock Inside App  "
                        };
                        let dock_btn = egui::Button::new(
                            RichText::new(dock_label)
                                .size(12.0)
                                .strong()
                                .color(Color32::WHITE),
                        )
                        .fill(FB_GREEN)
                        .stroke(Stroke::new(1.0_f32, Color32::from_rgb(59, 110, 34)))
                        .corner_radius(CornerRadius::same(3));
                        if ui.add_enabled(has_hwnd, dock_btn).clicked() {
                            toggle_dock = true;
                        }

                        ui.add_space(6.0);
                        let reload_btn = egui::Button::new(
                            RichText::new("  Reload Game  ")
                                .size(12.0)
                                .strong()
                                .color(Color32::WHITE),
                        )
                        .fill(FB_BLUE_BTN)
                        .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK))
                        .corner_radius(CornerRadius::same(3));
                        if ui.add(reload_btn).clicked() {
                            restart_game = Some(game_clone);
                        }
                    });
                });
            });

        egui::CentralPanel::default()
            .frame(egui::Frame::NONE.fill(BG_PAGE))
            .show(ctx, |ui| {
                if !has_hwnd {
                    ui.centered_and_justified(|ui| {
                        ui.vertical_centered(|ui| {
                            ui.add_space(ui.available_height() * 0.38);
                            ui.spinner();
                            ui.add_space(12.0);
                            ui.label(
                                RichText::new(format!("Starting {game_name}..."))
                                    .size(17.0)
                                    .strong()
                                    .color(TEXT_DARK),
                            );
                            ui.add_space(4.0);
                            ui.label(
                                RichText::new(format!("Connecting to {active_url}"))
                                    .size(12.0)
                                    .color(TEXT_MUTED),
                            );
                        });
                    });
                } else if !is_docked {
                    ui.centered_and_justified(|ui| {
                        ui.vertical_centered(|ui| {
                            ui.add_space(ui.available_height() * 0.36);
                            ui.label(
                                RichText::new(format!(
                                    "{game_name} is running in a separate window."
                                ))
                                .size(15.0)
                                .strong()
                                .color(TEXT_DARK),
                            );
                            ui.add_space(10.0);
                            if ui
                                .add(
                                    egui::Button::new(
                                        RichText::new("  Dock Back Inside Hub  ")
                                            .size(13.0)
                                            .strong()
                                            .color(Color32::WHITE),
                                    )
                                    .fill(FB_BLUE_BTN)
                                    .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK))
                                    .corner_radius(CornerRadius::same(3)),
                                )
                                .clicked()
                            {
                                toggle_dock = true;
                            }
                        });
                    });
                }
            });

        if toggle_dock {
            self.toggle_dock(ctx.pixels_per_point());
        }
        if go_back {
            self.stop_running_game();
        }
        if let Some(g) = restart_game {
            self.launch_game(g, None);
        }
    }

    fn render_menu_view(&mut self, ctx: &egui::Context) {
        let mut to_launch: Option<(GameEntry, Option<String>)> = None;
        let mut do_logout = false;

        let user_opt = self.session.as_ref().map(|s| s.user.clone());

        egui::TopBottomPanel::top("menu_header")
            .exact_height(52.0)
            .frame(
                egui::Frame::NONE
                    .fill(FB_BLUE)
                    .inner_margin(egui::Margin::symmetric(20, 8))
                    .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK)),
            )
            .show(ctx, |ui| {
                ui.horizontal_centered(|ui| {
                    ui.label(
                        RichText::new("fbclassic")
                            .size(19.0)
                            .strong()
                            .color(Color32::WHITE),
                    );

                    ui.add_space(12.0);
                    if let Some(u) = &user_opt {
                        let desired_url = u
                            .avatar_url
                            .clone()
                            .unwrap_or_else(|| format!("/api/avatar/{}", u.uid));
                        if self.avatar_loaded_url.as_deref() != Some(desired_url.as_str())
                            && self.avatar_rx.is_none()
                        {
                            self.start_avatar_fetch(desired_url, ctx.clone());
                        }
                        if let Some(tex) = &self.avatar_tex {
                            ui.add(
                                egui::Image::new(tex)
                                    .fit_to_exact_size(Vec2::new(30.0, 30.0))
                                    .corner_radius(CornerRadius::same(4)),
                            );
                            ui.add_space(6.0);
                        }
                        ui.label(
                            RichText::new(format!("Welcome, {}", u.farm_name))
                                .size(12.5)
                                .color(Color32::from_rgb(216, 223, 234)),
                        );
                        ui.add_space(6.0);
                        let uploading = self.avatar_upload_rx.is_some();
                        if ui
                            .add_enabled(
                                !uploading,
                                egui::Button::new(
                                    RichText::new(if uploading { "Uploading..." } else { "Avatar" })
                                        .size(11.0)
                                        .color(Color32::WHITE),
                                )
                                .fill(FB_BLUE_BTN)
                                .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK))
                                .corner_radius(CornerRadius::same(3)),
                            )
                            .on_hover_text("Change your avatar (synced across all games)")
                            .clicked()
                        {
                            self.start_avatar_upload(ctx.clone());
                        }
                    }

                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if ui
                            .add(
                                egui::Button::new(
                                    RichText::new("Log Out")
                                        .size(12.0)
                                        .strong()
                                        .color(Color32::WHITE),
                                )
                                .fill(FB_BLUE_BTN)
                                .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK))
                                .corner_radius(CornerRadius::same(3)),
                            )
                            .clicked()
                        {
                            do_logout = true;
                        }

                        if let Some(u) = &user_opt {
                            if u.is_moderator {
                                ui.add_space(6.0);
                                if ui
                                    .add(
                                        egui::Button::new(
                                            RichText::new("Mod Panel")
                                                .size(12.0)
                                                .strong()
                                                .color(Color32::WHITE),
                                        )
                                        .fill(FB_GREEN)
                                        .stroke(Stroke::new(1.0_f32, Color32::from_rgb(59, 110, 34)))
                                        .corner_radius(CornerRadius::same(3)),
                                    )
                                    .clicked()
                                {
                                    if let Some(g) =
                                        self.catalog.games.iter().find(|g| g.enabled)
                                    {
                                        to_launch = Some((g.clone(), Some("/mod".to_string())));
                                    }
                                }
                            }
                        }

                        ui.add_space(8.0);
                        self.render_server_pill(ui);

                        ui.add_space(6.0);
                        if ui
                            .add(
                                egui::Button::new(
                                    RichText::new("Reload")
                                        .size(11.5)
                                        .strong()
                                        .color(Color32::WHITE),
                                )
                                .fill(FB_BLUE_BTN)
                                .stroke(Stroke::new(1.0_f32, FB_BLUE_DARK))
                                .corner_radius(CornerRadius::same(3)),
                            )
                            .clicked()
                        {
                            let (remote, local) = self.active_api_bases();
                            *self.server_state.lock().unwrap() = ServerState::Checking;
                            spawn_health_check(
                                remote.clone(),
                                local.clone(),
                                Arc::clone(&self.server_state),
                                ctx.clone(),
                            );
                            if let Some(sess) = &self.session {
                                self.auth_rx = Some(spawn_session_refresh(
                                    remote,
                                    local,
                                    sess.token.clone(),
                                    ctx.clone(),
                                ));
                            }
                        }

                        ui.add_space(10.0);
                        ui.add(
                            egui::TextEdit::singleline(&mut self.search_filter)
                                .hint_text("Search games...")
                                .desired_width(150.0),
                        );
                    });
                });
            });

        egui::TopBottomPanel::bottom("menu_footer")
            .exact_height(30.0)
            .frame(
                egui::Frame::NONE
                    .fill(BG_HEADER_LIGHT)
                    .inner_margin(egui::Margin::symmetric(20, 6))
                    .stroke(Stroke::new(1.0_f32, BORDER_BLUE)),
            )
            .show(ctx, |ui| {
                self.render_runtime_footer(ui);
            });

        egui::CentralPanel::default()
            .frame(
                egui::Frame::NONE
                    .fill(BG_PAGE)
                    .inner_margin(egui::Margin::symmetric(22, 16)),
            )
            .show(ctx, |ui| {
                egui::ScrollArea::vertical()
                    .auto_shrink([false, false])
                    .show(ui, |ui| {
                        if let Some((msg, is_err)) = &self.status_msg {
                            let bg = if *is_err {
                                Color32::from_rgb(253, 232, 232)
                            } else {
                                Color32::from_rgb(231, 243, 255)
                            };
                            let border = if *is_err {
                                Color32::from_rgb(224, 93, 93)
                            } else {
                                Color32::from_rgb(138, 180, 248)
                            };
                            let fg = if *is_err {
                                Color32::from_rgb(155, 28, 28)
                            } else {
                                Color32::from_rgb(28, 77, 141)
                            };
                            egui::Frame::NONE
                                .fill(bg)
                                .stroke(Stroke::new(1.0_f32, border))
                                .corner_radius(CornerRadius::same(3))
                                .inner_margin(egui::Margin::symmetric(12, 9))
                                .show(ui, |ui| {
                                    ui.label(RichText::new(msg).size(12.5).strong().color(fg));
                                });
                            ui.add_space(12.0);
                        }

                        let filter_lower = self.search_filter.trim().to_lowercase();
                        if let Some(featured) = self
                            .catalog
                            .games
                            .iter()
                            .find(|g| {
                                g.featured
                                    && (filter_lower.is_empty()
                                        || g.name.to_lowercase().contains(&filter_lower))
                            })
                            .cloned()
                        {
                            egui::Frame::NONE
                                .fill(BG_CARD)
                                .stroke(Stroke::new(1.0_f32, BORDER_BLUE))
                                .corner_radius(CornerRadius::same(4))
                                .inner_margin(egui::Margin::symmetric(20, 16))
                                .show(ui, |ui| {
                                    ui.horizontal(|ui| {
                                        if let Some(tex) = &self.fv_logo_tex {
                                            let max_w = 200.0;
                                            let aspect =
                                                tex.size_vec2().y / tex.size_vec2().x.max(1.0);
                                            ui.add(
                                                egui::Image::new(tex)
                                                    .fit_to_exact_size(Vec2::new(
                                                        max_w,
                                                        max_w * aspect,
                                                    ))
                                                    .corner_radius(CornerRadius::same(3)),
                                            );
                                            ui.add_space(18.0);
                                        }

                                        ui.vertical(|ui| {
                                            ui.horizontal(|ui| {
                                                egui::Frame::NONE
                                                    .fill(BG_HEADER_LIGHT)
                                                    .stroke(Stroke::new(1.0_f32, BORDER_BLUE))
                                                    .corner_radius(CornerRadius::same(3))
                                                    .inner_margin(egui::Margin::symmetric(7, 2))
                                                    .show(ui, |ui| {
                                                        ui.label(
                                                            RichText::new("FEATURED - LIVE")
                                                                .size(10.0)
                                                                .strong()
                                                                .color(FB_BLUE),
                                                        );
                                                    });
                                                ui.label(
                                                    RichText::new(format!(
                                                        "{} - {}",
                                                        featured.genre, featured.year
                                                    ))
                                                    .size(11.5)
                                                    .color(TEXT_MUTED),
                                                );
                                            });

                                            ui.add_space(4.0);
                                            ui.label(
                                                RichText::new(&featured.name)
                                                    .size(22.0)
                                                    .strong()
                                                    .color(TEXT_DARK),
                                            );
                                            ui.add_space(4.0);
                                            ui.label(
                                                RichText::new(&featured.tagline)
                                                    .size(13.0)
                                                    .color(TEXT_BODY),
                                            );
                                            ui.add_space(12.0);

                                            let play_btn = egui::Button::new(
                                                RichText::new("   Play Now   ")
                                                    .size(14.5)
                                                    .strong()
                                                    .color(Color32::WHITE),
                                            )
                                            .fill(FB_GREEN)
                                            .stroke(Stroke::new(
                                                1.0_f32,
                                                Color32::from_rgb(59, 110, 34),
                                            ))
                                            .min_size(Vec2::new(180.0, 36.0))
                                            .corner_radius(CornerRadius::same(3));

                                            if ui
                                                .add(play_btn)
                                                .on_hover_cursor(egui::CursorIcon::PointingHand)
                                                .clicked()
                                            {
                                                to_launch = Some((featured.clone(), None));
                                            }
                                        });
                                    });
                                });

                            ui.add_space(16.0);
                        }

                        egui::Frame::NONE
                            .fill(BG_CARD)
                            .stroke(Stroke::new(1.0_f32, BORDER_BLUE))
                            .corner_radius(CornerRadius::same(4))
                            .show(ui, |ui| {
                                egui::Frame::NONE
                                    .fill(BG_HEADER_LIGHT)
                                    .stroke(Stroke::new(1.0_f32, BORDER_SUBTLE))
                                    .inner_margin(egui::Margin::symmetric(14, 8))
                                    .show(ui, |ui| {
                                        ui.set_width(ui.available_width());
                                        ui.label(
                                            RichText::new("Classic Games Library")
                                                .size(13.5)
                                                .strong()
                                                .color(FB_BLUE),
                                        );
                                    });

                                egui::Frame::NONE
                                    .inner_margin(egui::Margin::symmetric(14, 14))
                                    .show(ui, |ui| {
                                        let filtered_games: Vec<GameEntry> = self
                                            .catalog
                                            .games
                                            .iter()
                                            .filter(|g| {
                                                filter_lower.is_empty()
                                                    || g.name
                                                        .to_lowercase()
                                                        .contains(&filter_lower)
                                                    || g.genre
                                                        .to_lowercase()
                                                        .contains(&filter_lower)
                                            })
                                            .cloned()
                                            .collect();

                                        let avail_w = ui.available_width();
                                        let cols =
                                            ((avail_w / 250.0).floor() as usize).clamp(2, 4);
                                        let spacing = 12.0;
                                        let card_w = (avail_w - spacing * ((cols - 1) as f32))
                                            / (cols as f32);

                                        egui::Grid::new("classic_games_grid")
                                            .spacing(Vec2::new(spacing, spacing))
                                            .show(ui, |ui| {
                                                for (idx, game) in
                                                    filtered_games.iter().enumerate()
                                                {
                                                    self.render_game_card(
                                                        ui,
                                                        game,
                                                        card_w,
                                                        &mut to_launch,
                                                    );
                                                    if (idx + 1) % cols == 0 {
                                                        ui.end_row();
                                                    }
                                                }
                                            });
                                    });
                            });

                        ui.add_space(14.0);
                    });
            });

        let _ = &self.base_dir;
        if do_logout {
            self.logout();
        } else if let Some((game, next_p)) = to_launch {
            self.launch_game(game, next_p);
        }
    }

    fn render_game_card(
        &self,
        ui: &mut egui::Ui,
        game: &GameEntry,
        card_w: f32,
        to_launch: &mut Option<(GameEntry, Option<String>)>,
    ) {
        let accent = Color32::from_rgb(game.accent_rgb[0], game.accent_rgb[1], game.accent_rgb[2]);
        let is_playable = game.enabled && (!game.url.is_empty() || !game.local_url.is_empty());

        egui::Frame::NONE
            .fill(Color32::from_rgb(249, 250, 252))
            .stroke(Stroke::new(1.0_f32, BORDER_SUBTLE))
            .corner_radius(CornerRadius::same(4))
            .inner_margin(egui::Margin::symmetric(12, 12))
            .show(ui, |ui| {
                ui.set_width((card_w - 26.0).max(170.0));
                ui.set_min_height(136.0);

                ui.vertical(|ui| {
                    ui.horizontal(|ui| {
                        if game.id == "farmville" {
                            if let Some(tex) = &self.fv_icon_tex {
                                ui.add(
                                    egui::Image::new(tex)
                                        .fit_to_exact_size(Vec2::new(36.0, 36.0))
                                        .corner_radius(CornerRadius::same(4)),
                                );
                            }
                        } else {
                            let (rx, _) =
                                ui.allocate_exact_size(Vec2::new(32.0, 32.0), Sense::hover());
                            ui.painter().rect_filled(rx, CornerRadius::same(4), accent);
                            let initials: String = game
                                .name
                                .chars()
                                .filter(|c| c.is_uppercase())
                                .take(2)
                                .collect();
                            let badge_txt = if initials.is_empty() {
                                game.name.chars().next().unwrap_or('G').to_string()
                            } else {
                                initials
                            };
                            ui.painter().text(
                                rx.center(),
                                egui::Align2::CENTER_CENTER,
                                badge_txt,
                                FontId::proportional(13.0),
                                Color32::WHITE,
                            );
                        }

                        ui.add_space(6.0);
                        ui.vertical(|ui| {
                            ui.label(
                                RichText::new(&game.name)
                                    .size(14.5)
                                    .strong()
                                    .color(TEXT_DARK),
                            );
                            ui.label(
                                RichText::new(format!("{} - {}", game.genre, game.year))
                                    .size(11.0)
                                    .color(TEXT_MUTED),
                            );
                        });
                    });

                    ui.add_space(8.0);
                    ui.label(
                        RichText::new(&game.tagline)
                            .size(11.5)
                            .color(TEXT_BODY),
                    );
                    ui.add_space(10.0);

                    if is_playable {
                        let btn = egui::Button::new(
                            RichText::new("Play Now")
                                .size(12.5)
                                .strong()
                                .color(Color32::WHITE),
                        )
                        .fill(FB_GREEN)
                        .stroke(Stroke::new(1.0_f32, Color32::from_rgb(59, 110, 34)))
                        .min_size(Vec2::new(ui.available_width(), 28.0))
                        .corner_radius(CornerRadius::same(3));

                        if ui
                            .add(btn)
                            .on_hover_cursor(egui::CursorIcon::PointingHand)
                            .clicked()
                        {
                            *to_launch = Some((game.clone(), None));
                        }
                    } else {
                        let btn = egui::Button::new(
                            RichText::new("Coming Soon")
                                .size(12.0)
                                .color(TEXT_MUTED),
                        )
                        .fill(BG_HEADER_LIGHT)
                        .stroke(Stroke::new(1.0_f32, BORDER_SUBTLE))
                        .min_size(Vec2::new(ui.available_width(), 28.0))
                        .corner_radius(CornerRadius::same(3));

                        ui.add_enabled(false, btn);
                    }
                });
            });
    }
}

fn session_file_path() -> PathBuf {
    if let Ok(local_app_data) = env::var("LOCALAPPDATA") {
        PathBuf::from(local_app_data)
            .join("fbclassicHub")
            .join("session.json")
    } else {
        env::temp_dir().join("fbclassicHub").join("session.json")
    }
}

fn load_saved_session() -> Option<SavedSession> {
    let path = session_file_path();
    let txt = fs::read_to_string(path).ok()?;
    serde_json::from_str::<SavedSession>(&txt).ok()
}

fn save_session_to_disk(sess: &SavedSession) {
    let path = session_file_path();
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(json_str) = serde_json::to_string_pretty(sess) {
        let _ = fs::write(path, json_str);
    }
}

fn clear_saved_session() {
    let _ = fs::remove_file(session_file_path());
}

fn build_http_agent() -> ureq::Agent {
    let mut builder = ureq::AgentBuilder::new()
        .timeout_connect(Duration::from_secs(4))
        .timeout(Duration::from_secs(15))
        .user_agent(LAUNCHER_USER_AGENT);
    if let Ok(tls) = native_tls::TlsConnector::new() {
        builder = builder.tls_connector(Arc::new(tls));
    }
    builder.build()
}

fn pick_reachable_base(
    agent: &ureq::Agent,
    remote: &str,
    local: &str,
) -> Result<String, String> {
    let mut last_err = String::from("No server URL configured.");
    for candidate in [local, remote] {
        let base = candidate.trim().trim_end_matches('/');
        if base.is_empty() {
            continue;
        }
        let health_url = format!("{base}/health");
        match agent
            .get(&health_url)
            .set("ngrok-skip-browser-warning", "true")
            .call()
        {
            Ok(r) if r.status() == 200 => return Ok(base.to_string()),
            Ok(r) => last_err = format!("{base} returned HTTP {}", r.status()),
            Err(e) => last_err = format!("{base}: {e}"),
        }
    }
    Err(last_err)
}

fn spawn_session_refresh(
    remote: String,
    local: String,
    token: String,
    ctx: egui::Context,
) -> mpsc::Receiver<AuthActionResult> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let agent = build_http_agent();
        if let Ok(base) = pick_reachable_base(&agent, &remote, &local) {
            let url = format!("{base}/api/session");
            let payload = serde_json::json!({ "token": token });
            match agent
                .post(&url)
                .set("ngrok-skip-browser-warning", "true")
                .send_json(payload)
            {
                Ok(resp) => {
                    if let Ok(v) = resp.into_json::<serde_json::Value>() {
                        if v.get("ok").and_then(|b| b.as_bool()) == Some(true) {
                            if let Ok(user) =
                                serde_json::from_value::<UserSummary>(v["user"].clone())
                            {
                                let _ = tx.send(AuthActionResult::LoggedIn(SavedSession {
                                    token,
                                    user,
                                }));
                            }
                        }
                    }
                }
                Err(ureq::Error::Status(401, _)) => {
                    let _ = tx.send(AuthActionResult::SessionInvalid);
                }
                Err(_) => {}
            }
        }
        ctx.request_repaint();
    });
    rx
}

fn spawn_auth_post(
    remote: String,
    local: String,
    endpoint: &'static str,
    payload: serde_json::Value,
    ctx: egui::Context,
) -> mpsc::Receiver<AuthActionResult> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let agent = build_http_agent();
        let base = match pick_reachable_base(&agent, &remote, &local) {
            Ok(b) => b,
            Err(reason) => {
                let _ = tx.send(AuthActionResult::Error {
                    msg: format!("Hub server is currently unreachable ({reason})."),
                    needs_verification: false,
                    email: String::new(),
                });
                ctx.request_repaint();
                return;
            }
        };

        let url = format!("{base}{endpoint}");
        let res = match agent
            .post(&url)
            .set("ngrok-skip-browser-warning", "true")
            .send_json(payload)
        {
            Ok(resp) => parse_auth_json(resp),
            Err(ureq::Error::Status(_, resp)) => parse_auth_json(resp),
            Err(e) => AuthActionResult::Error {
                msg: format!("Connection error: {e}"),
                needs_verification: false,
                email: String::new(),
            },
        };
        let _ = tx.send(res);
        ctx.request_repaint();
    });
    rx
}

fn parse_auth_json(resp: ureq::Response) -> AuthActionResult {
    let Ok(v) = resp.into_json::<serde_json::Value>() else {
        return AuthActionResult::Error {
            msg: "Invalid server response.".to_string(),
            needs_verification: false,
            email: String::new(),
        };
    };

    if v.get("ok").and_then(|b| b.as_bool()) == Some(true) {
        if let (Some(tok), Some(user_val)) = (v.get("token").and_then(|s| s.as_str()), v.get("user"))
        {
            if let Ok(user) = serde_json::from_value::<UserSummary>(user_val.clone()) {
                return AuthActionResult::LoggedIn(SavedSession {
                    token: tok.to_string(),
                    user,
                });
            }
        }
        let msg = v
            .get("message")
            .and_then(|s| s.as_str())
            .unwrap_or("Success.")
            .to_string();
        return AuthActionResult::Notice(msg);
    }

    let msg = v
        .get("error")
        .and_then(|s| s.as_str())
        .unwrap_or("Request failed.")
        .to_string();
    let needs_verification = v
        .get("needs_verification")
        .and_then(|b| b.as_bool())
        .unwrap_or(false);
    let email = v
        .get("email")
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .to_string();
    AuthActionResult::Error {
        msg,
        needs_verification,
        email,
    }
}

fn draw_status_dot(ui: &mut egui::Ui, color: Color32) {
    let (rect, _) = ui.allocate_exact_size(Vec2::new(10.0, 10.0), Sense::hover());
    ui.painter().circle_filled(rect.center(), 4.5, color);
}

fn appdata_runtime_dir() -> PathBuf {
    if let Ok(local_app_data) = env::var("LOCALAPPDATA") {
        PathBuf::from(local_app_data)
            .join("fbclassicHub")
            .join("runtime_v1")
    } else {
        env::temp_dir().join("fbclassicHub").join("runtime_v1")
    }
}

fn spawn_runtime_extraction(
    dest_dir: PathBuf,
    state: Arc<Mutex<RuntimeState>>,
    ctx: egui::Context,
) {
    thread::spawn(move || {
        let res = extract_embedded_runtime(&dest_dir, &state, &ctx);
        match res {
            Ok(()) => {
                if let Ok(mut g) = state.lock() {
                    *g = RuntimeState::Ready(dest_dir);
                }
            }
            Err(e) => {
                if let Ok(mut g) = state.lock() {
                    *g = RuntimeState::Failed(e);
                }
            }
        }
        ctx.request_repaint();
    });
}

fn extract_embedded_runtime(
    dest_dir: &Path,
    state: &Arc<Mutex<RuntimeState>>,
    ctx: &egui::Context,
) -> Result<(), String> {
    fs::create_dir_all(dest_dir).map_err(|e| format!("Could not create runtime folder: {e}"))?;
    let reader = Cursor::new(EMBEDDED_RUNTIME_ZIP);
    let mut archive =
        zip::ZipArchive::new(reader).map_err(|e| format!("Corrupt embedded runtime zip: {e}"))?;
    let total = archive.len().max(1);

    for i in 0..archive.len() {
        let mut file = archive
            .by_index(i)
            .map_err(|e| format!("Zip entry error: {e}"))?;
        let Some(rel_path) = file.enclosed_name().map(|p| p.to_path_buf()) else {
            continue;
        };
        let outpath = dest_dir.join(rel_path);
        if file.is_dir() {
            fs::create_dir_all(&outpath).map_err(|e| e.to_string())?;
        } else {
            if let Some(parent) = outpath.parent() {
                fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
            let mut outfile = File::create(&outpath).map_err(|e| e.to_string())?;
            io::copy(&mut file, &mut outfile).map_err(|e| e.to_string())?;
        }
        if i % 8 == 0 {
            if let Ok(mut g) = state.lock() {
                *g = RuntimeState::Extracting((i as f32) / (total as f32));
            }
            ctx.request_repaint();
        }
    }
    Ok(())
}

fn configure_visuals(ctx: &egui::Context) {
    let mut visuals = egui::Visuals::light();
    visuals.panel_fill = BG_PAGE;
    visuals.window_fill = BG_CARD;
    visuals.extreme_bg_color = BG_CARD; // TextEdit background (white)
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0_f32, BORDER_BLUE);
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0_f32, BORDER_BLUE);
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.0_f32, FB_BLUE);
    visuals.widgets.active.bg_stroke = Stroke::new(1.5_f32, FB_BLUE);
    ctx.set_visuals(visuals);
}

fn load_catalog(base_dir: &Path) -> Catalog {
    let external = base_dir.join("games.json");
    if let Ok(txt) = fs::read_to_string(&external) {
        if let Ok(cat) = serde_json::from_str::<Catalog>(&txt) {
            return cat;
        }
    }
    serde_json::from_str::<Catalog>(EMBEDDED_GAMES_JSON).expect("Valid embedded games.json")
}

fn load_texture_from_bytes(
    ctx: &egui::Context,
    name: &str,
    bytes: &[u8],
) -> Option<TextureHandle> {
    let img = image::load_from_memory(bytes).ok()?.to_rgba8();
    let size = [img.width() as usize, img.height() as usize];
    let color_img = egui::ColorImage::from_rgba_unmultiplied(size, img.as_raw());
    Some(ctx.load_texture(name, color_img, egui::TextureOptions::LINEAR))
}

fn load_logo_texture(ctx: &egui::Context) -> Option<TextureHandle> {
    load_texture_from_bytes(ctx, "farmville_logo", EMBEDDED_FV_LOGO)
}

fn load_window_icon() -> Option<egui::IconData> {
    let img = image::load_from_memory(EMBEDDED_ICON).ok()?.to_rgba8();
    let (width, height) = img.dimensions();
    Some(egui::IconData {
        rgba: img.into_raw(),
        width,
        height,
    })
}

fn spawn_health_check(
    remote_url: String,
    local_url: String,
    state: Arc<Mutex<ServerState>>,
    ctx: egui::Context,
) {
    thread::spawn(move || {
        let agent = build_http_agent();

        let check = |base: &str| -> bool {
            let trimmed = base.trim().trim_end_matches('/');
            if trimmed.is_empty() {
                return false;
            }
            let url = format!("{trimmed}/health");
            agent
                .get(&url)
                .set("ngrok-skip-browser-warning", "true")
                .call()
                .map(|r| r.status() == 200)
                .unwrap_or(false)
        };

        let result = if check(&local_url) {
            ServerState::OnlineLocal
        } else if check(&remote_url) {
            ServerState::OnlineRemote
        } else {
            ServerState::Offline
        };

        if let Ok(mut guard) = state.lock() {
            *guard = result;
        }
        ctx.request_repaint();
    });
}

fn enumerate_mozilla_windows() -> Vec<(HWND, u32)> {
    unsafe extern "system" fn enum_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
        if IsWindowVisible(hwnd) == 0 {
            return 1;
        }
        let mut class_buf = [0u16; 64];
        let len = GetClassNameW(hwnd, class_buf.as_mut_ptr(), class_buf.len() as i32);
        if len > 0 {
            let class_name = String::from_utf16_lossy(&class_buf[..len as usize]);
            if class_name == "MozillaWindowClass" {
                let mut pid: u32 = 0;
                GetWindowThreadProcessId(hwnd, &mut pid);
                let list = &mut *(lparam as *mut Vec<(HWND, u32)>);
                list.push((hwnd, pid));
            }
        }
        1
    }

    let mut results: Vec<(HWND, u32)> = Vec::new();
    unsafe {
        EnumWindows(
            Some(enum_proc),
            (&mut results as *mut Vec<(HWND, u32)>) as LPARAM,
        );
    }
    results
}

fn find_target_mozilla_window(spawned_pid: u32, pre_existing: &HashSet<HWND>) -> Option<HWND> {
    let windows = enumerate_mozilla_windows();
    if let Some((hwnd, _)) = windows.iter().find(|(_, pid)| *pid == spawned_pid) {
        return Some(*hwnd);
    }
    windows
        .into_iter()
        .find(|(hwnd, _)| !pre_existing.contains(hwnd))
        .map(|(hwnd, _)| hwnd)
}

fn compute_target_screen_rect(parent_hwnd: HWND, top_px: i32) -> Option<(i32, i32, i32, i32)> {
    unsafe {
        let mut rc = RECT {
            left: 0,
            top: 0,
            right: 0,
            bottom: 0,
        };
        if GetClientRect(parent_hwnd, &mut rc) == 0 {
            return None;
        }
        let mut pt = POINT { x: 0, y: top_px };
        if ClientToScreen(parent_hwnd, &mut pt) == 0 {
            return None;
        }
        let w = (rc.right - rc.left).max(100);
        let h = (rc.bottom - rc.top - top_px).max(100);
        Some((pt.x, pt.y, w, h))
    }
}

fn attach_owned_popup(child_hwnd: HWND, parent_hwnd: HWND, top_px: i32) {
    unsafe {
        SetParent(child_hwnd, 0);

        let ex_style = GetWindowLongPtrW(child_hwnd, GWL_EXSTYLE) as u32;
        let clean_ex = (ex_style
            & !(WS_EX_APPWINDOW | WS_EX_DLGMODALFRAME | WS_EX_WINDOWEDGE | WS_EX_CLIENTEDGE))
            | WS_EX_TOOLWINDOW;
        SetWindowLongPtrW(child_hwnd, GWL_EXSTYLE, clean_ex as isize);

        let style = GetWindowLongPtrW(child_hwnd, GWL_STYLE) as u32;
        let stripped = style
            & !(WS_CHILD
                | WS_CAPTION
                | WS_THICKFRAME
                | WS_MINIMIZEBOX
                | WS_MAXIMIZEBOX
                | WS_SYSMENU
                | WS_BORDER
                | WS_DLGFRAME);
        let popup_style = stripped | WS_POPUP | WS_VISIBLE | WS_CLIPCHILDREN | WS_CLIPSIBLINGS;
        SetWindowLongPtrW(child_hwnd, GWL_STYLE, popup_style as isize);
        SetWindowLongPtrW(child_hwnd, GWLP_HWNDPARENT, parent_hwnd);

        let (sx, sy, w, h) =
            compute_target_screen_rect(parent_hwnd, top_px).unwrap_or((100, 100, 1024, 700));
        SetWindowPos(
            child_hwnd,
            0,
            sx,
            sy,
            w,
            h,
            SWP_FRAMECHANGED | SWP_SHOWWINDOW | SWP_NOZORDER,
        );
        ShowWindow(child_hwnd, SW_SHOW);
        SetForegroundWindow(child_hwnd);
    }
}

fn undock_hwnd(child_hwnd: HWND) {
    unsafe {
        SetParent(child_hwnd, 0);
        SetWindowLongPtrW(child_hwnd, GWLP_HWNDPARENT, 0);

        let ex_style = GetWindowLongPtrW(child_hwnd, GWL_EXSTYLE) as u32;
        let app_ex = (ex_style & !WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW;
        SetWindowLongPtrW(child_hwnd, GWL_EXSTYLE, app_ex as isize);

        let style = (WS_OVERLAPPEDWINDOW | WS_VISIBLE) as isize;
        SetWindowLongPtrW(child_hwnd, GWL_STYLE, style);
        SetWindowPos(
            child_hwnd,
            0,
            100,
            80,
            1150,
            780,
            SWP_FRAMECHANGED | SWP_SHOWWINDOW | SWP_NOZORDER,
        );
        ShowWindow(child_hwnd, SW_RESTORE);
        SetForegroundWindow(child_hwnd);
    }
}

fn spawn_dock_tracker_thread(shared: Arc<DockSyncShared>) {
    thread::spawn(move || {
        let mut last_rect = (0, 0, 0, 0);
        let mut was_hidden = false;

        while shared.alive.load(Ordering::Relaxed) {
            thread::sleep(Duration::from_millis(12));

            let r_hwnd = shared.rust_hwnd.load(Ordering::Relaxed);
            let b_hwnd = shared.basilisk_hwnd.load(Ordering::Relaxed);
            let docked = shared.docked.load(Ordering::Relaxed);

            if r_hwnd == 0 || b_hwnd == 0 || !docked {
                last_rect = (0, 0, 0, 0);
                continue;
            }

            unsafe {
                if IsWindow(b_hwnd) == 0 || IsWindow(r_hwnd) == 0 {
                    continue;
                }

                if IsIconic(r_hwnd) != 0 {
                    if !was_hidden {
                        ShowWindow(b_hwnd, SW_HIDE);
                        was_hidden = true;
                    }
                    continue;
                } else if was_hidden {
                    ShowWindow(b_hwnd, SW_SHOWNA);
                    was_hidden = false;
                    last_rect = (0, 0, 0, 0);
                }

                let top_px = shared.top_bar_px.load(Ordering::Relaxed);
                if let Some(target) = compute_target_screen_rect(r_hwnd, top_px) {
                    if target != last_rect {
                        SetWindowPos(
                            b_hwnd,
                            0,
                            target.0,
                            target.1,
                            target.2,
                            target.3,
                            SWP_NOZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS,
                        );
                        last_rect = target;
                    }
                }
            }
        }
    });
}

fn encode_base64(data: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity((data.len() + 2) / 3 * 4);
    for chunk in data.chunks(3) {
        let b0 = chunk[0] as usize;
        let b1 = if chunk.len() > 1 { chunk[1] as usize } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as usize } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[(n >> 18) & 63] as char);
        out.push(TABLE[(n >> 12) & 63] as char);
        out.push(if chunk.len() > 1 { TABLE[(n >> 6) & 63] as char } else { '=' });
        out.push(if chunk.len() > 2 { TABLE[n & 63] as char } else { '=' });
    }
    out
}

fn main() -> eframe::Result<()> {
    let mut viewport = egui::ViewportBuilder::default()
        .with_title("fbclassic Games Hub")
        .with_inner_size([1120.0, 760.0])
        .with_min_inner_size([860.0, 600.0]);

    if let Some(icon) = load_window_icon() {
        viewport = viewport.with_icon(Arc::new(icon));
    }

    let options = eframe::NativeOptions {
        viewport,
        ..Default::default()
    };

    eframe::run_native(
        "fbclassic Games Hub",
        options,
        Box::new(|cc| Ok(Box::new(ClassicHubApp::new(cc)))),
    )
}
