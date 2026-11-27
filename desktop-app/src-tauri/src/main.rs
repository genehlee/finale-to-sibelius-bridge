#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};
use tauri::ipc::Channel;
use tauri::Manager;
use tauri_plugin_shell::process::CommandEvent;
use tauri_plugin_shell::ShellExt;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct ConversionSummary {
    mxl_path: String,
    plg_path: String,
    installed_plg_path: String,
    breaks_applied: usize,
    overrides_applied: usize,
    warnings: Vec<String>,
    opened_in_sibelius: bool,
    open_target_description: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum SidecarProgressEvent {
    BatchStarted {
        total: usize,
    },
    FileQueued {
        index: usize,
        total: usize,
        musx_path: String,
        file_name: String,
    },
    Stage {
        index: usize,
        total: usize,
        musx_path: String,
        stage: String,
        payload: serde_json::Value,
    },
    Log {
        index: usize,
        total: usize,
        musx_path: String,
        stream: String,
        line: String,
    },
    FileCompleted {
        index: usize,
        total: usize,
        musx_path: String,
        summary: ConversionSummary,
    },
    FileFailed {
        index: usize,
        total: usize,
        musx_path: String,
        error: String,
    },
    BatchFinished {
        total: usize,
        succeeded: usize,
        failed: usize,
    },
}

#[derive(Debug, Clone, Serialize)]
struct BatchConversionResult {
    results: Vec<FileConversionOutcome>,
}

#[derive(Debug, Clone, Serialize)]
struct FileConversionOutcome {
    musx_path: String,
    ok: bool,
    summary: Option<ConversionSummary>,
    error: Option<String>,
}

fn detect_sibelius_plugin_dir() -> Result<PathBuf, String> {
    #[cfg(target_os = "macos")]
    {
        let home = dirs::home_dir().ok_or("Could not resolve macOS home directory")?;
        return Ok(home
            .join("Library")
            .join("Application Support")
            .join("Avid")
            .join("Sibelius")
            .join("Plugins")
            .join("FinaleBridge"));
    }

    #[cfg(target_os = "windows")]
    {
        let appdata = dirs::data_dir().ok_or("Could not resolve Windows APPDATA directory")?;
        return Ok(appdata
            .join("Avid")
            .join("Sibelius")
            .join("Plugins")
            .join("FinaleBridge"));
    }

    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    {
        let data_dir = dirs::data_dir().ok_or("Could not resolve user data directory")?;
        Ok(data_dir
            .join("Avid")
            .join("Sibelius")
            .join("Plugins")
            .join("FinaleBridge"))
    }
}

fn is_musx_file(path: &Path) -> bool {
    path.is_file()
        && path
            .extension()
            .and_then(|ext| ext.to_str())
            .is_some_and(|ext| ext.eq_ignore_ascii_case("musx"))
}

fn collect_musx_files_recursive(dir: &Path, collected: &mut BTreeSet<PathBuf>) -> Result<(), String> {
    let entries = fs::read_dir(dir)
        .map_err(|e| format!("Failed to read directory {}: {}", dir.display(), e))?;
    for entry in entries {
        let entry = entry.map_err(|e| e.to_string())?;
        let file_type = entry.file_type().map_err(|e| e.to_string())?;
        let path = entry.path();
        if file_type.is_dir() && !file_type.is_symlink() {
            collect_musx_files_recursive(&path, collected)?;
        } else if file_type.is_file() && is_musx_file(&path) {
            collected.insert(path);
        }
    }
    Ok(())
}

#[tauri::command]
fn discover_musx_files(paths: Vec<String>) -> Result<Vec<String>, String> {
    let mut found = BTreeSet::new();
    for raw in paths {
        let path = PathBuf::from(&raw);
        if path.is_dir() {
            collect_musx_files_recursive(&path, &mut found)?;
        } else if is_musx_file(&path) {
            found.insert(path);
        }
    }
    Ok(found
        .into_iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect())
}

fn resolve_template_path(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    let resource_dir = app.path().resource_dir().map_err(|e| e.to_string())?;
    let candidates = [
        resource_dir.join("sibelius-runtime").join("template.plg"),
        resource_dir
            .join("_up_")
            .join("_up_")
            .join("sibelius-runtime")
            .join("template.plg"),
        resource_dir.join("template.plg"),
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("..")
            .join("sibelius-runtime")
            .join("template.plg"),
    ];

    for candidate in candidates {
        if candidate.is_file() {
            return Ok(candidate);
        }
    }

    Err(format!(
        "Could not locate bundled template.plg in resource dir {}",
        resource_dir.display()
    ))
}

fn resolve_sidecar_command(
    app: &tauri::AppHandle,
) -> Result<tauri_plugin_shell::process::Command, String> {
    app.shell()
        .sidecar("f2s-engine")
        .map_err(|err| format!("Could not resolve f2s-engine sidecar: {err}"))
}

#[allow(deprecated)]
fn open_mxl_in_sibelius_or_default(
    app: &tauri::AppHandle,
    mxl_path: &Path,
) -> (bool, String) {
    let mxl_str = mxl_path.to_string_lossy().into_owned();

    #[cfg(target_os = "macos")]
    {
        for app_name in ["Sibelius", "Sibelius Ultimate"] {
            if let Ok(status) = std::process::Command::new("open")
                .args(["-a", app_name, &mxl_str])
                .status()
            {
                if status.success() {
                    return (
                        true,
                        format!("Opened .mxl directly in {} via macOS LaunchServices", app_name),
                    );
                }
            }
        }
    }

    #[cfg(target_os = "windows")]
    {
        let candidates = [
            PathBuf::from(r"C:\Program Files\Avid\Sibelius\Sibelius.exe"),
            PathBuf::from(r"C:\Program Files\Avid\Sibelius Ultimate\Sibelius.exe"),
        ];
        for exe in candidates {
            if exe.is_file() && std::process::Command::new(&exe).arg(&mxl_str).spawn().is_ok() {
                return (
                    true,
                    format!("Opened .mxl directly in {}", exe.display()),
                );
            }
        }
    }

    match app.shell().open(&mxl_str, None) {
        Ok(()) => (
            false,
            "Opened .mxl via OS default file association".to_string(),
        ),
        Err(err) => (
            false,
            format!("Conversion succeeded, but opening .mxl failed: {}", err),
        ),
    }
}

fn validate_preset(preset: &str) -> Result<&str, String> {
    match preset {
        "hybrid" | "strict" => Ok(preset),
        other => Err(format!("Unsupported preset '{}': expected 'hybrid' or 'strict'", other)),
    }
}

fn process_stdout_chunk(
    chunk: &[u8],
    stdout_buffer: &mut String,
    index: usize,
    total: usize,
    musx_path: &str,
    on_progress: &Channel<SidecarProgressEvent>,
    completed_payload: &mut Option<serde_json::Value>,
    sidecar_error: &mut Option<String>,
) {
    stdout_buffer.push_str(&String::from_utf8_lossy(chunk));

    while let Some(pos) = stdout_buffer.find(['\n', '\r']) {
        let line = stdout_buffer[..pos].trim().to_string();
        let drain_len = if stdout_buffer[pos..].starts_with("\r\n") {
            pos + 2
        } else {
            pos + 1
        };
        stdout_buffer.drain(..drain_len);

        if line.is_empty() {
            continue;
        }

        handle_stdout_line(
            &line,
            index,
            total,
            musx_path,
            on_progress,
            completed_payload,
            sidecar_error,
        );
    }
}

fn handle_stdout_line(
    line: &str,
    index: usize,
    total: usize,
    musx_path: &str,
    on_progress: &Channel<SidecarProgressEvent>,
    completed_payload: &mut Option<serde_json::Value>,
    sidecar_error: &mut Option<String>,
) {
    if let Ok(val) = serde_json::from_str::<serde_json::Value>(line) {
        if let Some(stage) = val.get("stage").and_then(|s| s.as_str()) {
            let _ = on_progress.send(SidecarProgressEvent::Stage {
                index,
                total,
                musx_path: musx_path.to_string(),
                stage: stage.to_string(),
                payload: val.clone(),
            });
            if stage == "completed" {
                *completed_payload = Some(val);
            } else if stage == "error" {
                if let Some(msg) = val.get("message").and_then(|m| m.as_str()) {
                    *sidecar_error = Some(msg.to_string());
                }
            }
            return;
        }
    }

    let _ = on_progress.send(SidecarProgressEvent::Log {
        index,
        total,
        musx_path: musx_path.to_string(),
        stream: "stdout".to_string(),
        line: line.to_string(),
    });
}

async fn run_single_conversion(
    app: &tauri::AppHandle,
    musx_path: &str,
    preset: &str,
    open_after: bool,
    index: usize,
    total: usize,
    on_progress: &Channel<SidecarProgressEvent>,
) -> Result<ConversionSummary, String> {
    let input_path = PathBuf::from(musx_path);
    if !is_musx_file(&input_path) {
        return Err(format!("Expected an existing .musx file: {}", musx_path));
    }

    let stem = input_path
        .file_stem()
        .and_then(|s| s.to_str())
        .ok_or_else(|| format!("Invalid .musx filename: {}", musx_path))?;

    let out_dir = input_path
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join("FinaleBridge_Output");
    fs::create_dir_all(&out_dir).map_err(|e| e.to_string())?;

    let staged_plg_path = out_dir.join(format!("Patch_{}.plg", stem));
    let expected_mxl_path = out_dir.join(format!("{}.mxl", stem));
    let template_path = resolve_template_path(app)?;

    let sidecar = resolve_sidecar_command(app)?
        .set_raw_out(true)
        .args([
            input_path.to_string_lossy().as_ref(),
            "--out-dir",
            out_dir.to_string_lossy().as_ref(),
            "--plg-out",
            staged_plg_path.to_string_lossy().as_ref(),
            "--template",
            template_path.to_string_lossy().as_ref(),
            "--preset",
            preset,
        ]);

    let (mut rx, _child) = sidecar.spawn().map_err(|e| format!("Failed to spawn f2s-engine: {}", e))?;

    let mut stdout_buffer = String::new();
    let mut stderr_lines: Vec<String> = Vec::new();
    let mut completed_payload: Option<serde_json::Value> = None;
    let mut sidecar_error: Option<String> = None;
    let mut exit_code: Option<i32> = None;
    let mut spawn_error: Option<String> = None;

    while let Some(event) = rx.recv().await {
        match event {
            CommandEvent::Stdout(chunk) => {
                process_stdout_chunk(
                    &chunk,
                    &mut stdout_buffer,
                    index,
                    total,
                    musx_path,
                    on_progress,
                    &mut completed_payload,
                    &mut sidecar_error,
                );
            }
            CommandEvent::Stderr(chunk) => {
                let text = String::from_utf8_lossy(&chunk);
                for line in text.lines() {
                    let trimmed = line.trim();
                    if !trimmed.is_empty() {
                        stderr_lines.push(trimmed.to_string());
                        let _ = on_progress.send(SidecarProgressEvent::Log {
                            index,
                            total,
                            musx_path: musx_path.to_string(),
                            stream: "stderr".to_string(),
                            line: trimmed.to_string(),
                        });
                    }
                }
            }
            CommandEvent::Error(err) => {
                spawn_error = Some(err);
            }
            CommandEvent::Terminated(payload) => {
                exit_code = payload.code;
            }
            _ => {}
        }
    }

    let trailing = stdout_buffer.trim().to_string();
    if !trailing.is_empty() {
        handle_stdout_line(
            &trailing,
            index,
            total,
            musx_path,
            on_progress,
            &mut completed_payload,
            &mut sidecar_error,
        );
    }

    if let Some(err) = spawn_error {
        return Err(format!("Sidecar I/O error: {}", err));
    }

    if exit_code != Some(0) {
        if let Some(msg) = sidecar_error {
            return Err(msg);
        }
        let stderr_text = stderr_lines.join("\n");
        return Err(if stderr_text.is_empty() {
            format!("f2s-engine exited with code {:?}", exit_code)
        } else {
            stderr_text
        });
    }

    let payload = completed_payload.ok_or("Sidecar finished without returning completion payload")?;

    let breaks_applied = payload
        .get("breaks_applied")
        .and_then(|v| v.as_u64())
        .ok_or("Completion payload missing breaks_applied")? as usize;
    let overrides_applied = payload
        .get("overrides_applied")
        .and_then(|v| v.as_u64())
        .ok_or("Completion payload missing overrides_applied")? as usize;
    let warnings = payload
        .get("warnings")
        .and_then(|v| serde_json::from_value::<Vec<String>>(v.clone()).ok())
        .unwrap_or_default();

    if !expected_mxl_path.is_file() {
        return Err(format!(
            "Expected .mxl output was not created at {}",
            expected_mxl_path.display()
        ));
    }
    if !staged_plg_path.is_file() {
        return Err(format!(
            "Expected .plg output was not created at {}",
            staged_plg_path.display()
        ));
    }

    let plugin_dir = detect_sibelius_plugin_dir()?;
    fs::create_dir_all(&plugin_dir).map_err(|e| {
        format!(
            "Failed to create Sibelius plugin directory {}: {}",
            plugin_dir.display(),
            e
        )
    })?;
    let installed_plg_path = plugin_dir.join(format!("Patch_{}.plg", stem));
    fs::copy(&staged_plg_path, &installed_plg_path).map_err(|e| {
        format!(
            "Failed to install .plg to {}: {}",
            installed_plg_path.display(),
            e
        )
    })?;

    let (opened_in_sibelius, open_target_description) = if open_after {
        open_mxl_in_sibelius_or_default(app, &expected_mxl_path)
    } else {
        (
            false,
            "Auto-open skipped for multi-score batch; open .mxl manually or via Sibelius".to_string(),
        )
    };

    Ok(ConversionSummary {
        mxl_path: expected_mxl_path.to_string_lossy().into_owned(),
        plg_path: staged_plg_path.to_string_lossy().into_owned(),
        installed_plg_path: installed_plg_path.to_string_lossy().into_owned(),
        breaks_applied,
        overrides_applied,
        warnings,
        opened_in_sibelius,
        open_target_description,
    })
}

#[tauri::command]
async fn convert_musx_batch(
    app: tauri::AppHandle,
    musx_paths: Vec<String>,
    preset: String,
    open_after: Option<bool>,
    on_progress: Channel<SidecarProgressEvent>,
) -> Result<BatchConversionResult, String> {
    let valid_preset = validate_preset(&preset)?.to_string();
    let discovered = discover_musx_files(musx_paths)?;
    if discovered.is_empty() {
        return Err("No .musx files found in the selected files or folders".to_string());
    }

    let total = discovered.len();
    let should_open_after = open_after.unwrap_or(total == 1);
    let _ = on_progress.send(SidecarProgressEvent::BatchStarted { total });

    let mut results = Vec::with_capacity(total);
    let mut succeeded = 0usize;
    let mut failed = 0usize;

    for (idx, musx_path) in discovered.iter().enumerate() {
        let index = idx + 1;
        let file_name = Path::new(musx_path)
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or(musx_path.as_str())
            .to_string();

        let _ = on_progress.send(SidecarProgressEvent::FileQueued {
            index,
            total,
            musx_path: musx_path.clone(),
            file_name,
        });

        match run_single_conversion(
            &app,
            musx_path,
            &valid_preset,
            should_open_after,
            index,
            total,
            &on_progress,
        )
        .await
        {
            Ok(summary) => {
                succeeded += 1;
                let _ = on_progress.send(SidecarProgressEvent::FileCompleted {
                    index,
                    total,
                    musx_path: musx_path.clone(),
                    summary: summary.clone(),
                });
                results.push(FileConversionOutcome {
                    musx_path: musx_path.clone(),
                    ok: true,
                    summary: Some(summary),
                    error: None,
                });
            }
            Err(err) => {
                failed += 1;
                let _ = on_progress.send(SidecarProgressEvent::FileFailed {
                    index,
                    total,
                    musx_path: musx_path.clone(),
                    error: err.clone(),
                });
                results.push(FileConversionOutcome {
                    musx_path: musx_path.clone(),
                    ok: false,
                    summary: None,
                    error: Some(err),
                });
            }
        }
    }

    let _ = on_progress.send(SidecarProgressEvent::BatchFinished {
        total,
        succeeded,
        failed,
    });

    Ok(BatchConversionResult { results })
}

#[tauri::command]
async fn convert_musx_score(
    app: tauri::AppHandle,
    musx_path: String,
    preset: String,
    on_progress: Channel<SidecarProgressEvent>,
) -> Result<ConversionSummary, String> {
    let valid_preset = validate_preset(&preset)?.to_string();
    let _ = on_progress.send(SidecarProgressEvent::BatchStarted { total: 1 });
    let file_name = Path::new(&musx_path)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or(musx_path.as_str())
        .to_string();
    let _ = on_progress.send(SidecarProgressEvent::FileQueued {
        index: 1,
        total: 1,
        musx_path: musx_path.clone(),
        file_name,
    });

    match run_single_conversion(&app, &musx_path, &valid_preset, true, 1, 1, &on_progress).await {
        Ok(summary) => {
            let _ = on_progress.send(SidecarProgressEvent::FileCompleted {
                index: 1,
                total: 1,
                musx_path,
                summary: summary.clone(),
            });
            let _ = on_progress.send(SidecarProgressEvent::BatchFinished {
                total: 1,
                succeeded: 1,
                failed: 0,
            });
            Ok(summary)
        }
        Err(err) => {
            let _ = on_progress.send(SidecarProgressEvent::FileFailed {
                index: 1,
                total: 1,
                musx_path,
                error: err.clone(),
            });
            let _ = on_progress.send(SidecarProgressEvent::BatchFinished {
                total: 1,
                succeeded: 0,
                failed: 1,
            });
            Err(err)
        }
    }
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_shell::init())
        .invoke_handler(tauri::generate_handler![
            discover_musx_files,
            convert_musx_score,
            convert_musx_batch
        ])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
