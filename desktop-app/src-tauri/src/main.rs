#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::{Deserialize, Serialize};
use std::fs;
use std::path::PathBuf;
use tauri::Manager;
use tauri_plugin_shell::ShellExt;

#[derive(Debug, Serialize, Deserialize)]
struct ConversionSummary {
    mxl_path: String,
    plg_path: String,
    breaks_applied: usize,
    overrides_applied: usize,
    warnings: Vec<String>,
}

fn detect_sibelius_plugin_dir() -> Result<PathBuf, String> {
    #[cfg(target_os = "macos")]
    {
        let home = dirs::home_dir().ok_or("Could not resolve macOS home directory")?;
        Ok(home
            .join("Library")
            .join("Application Support")
            .join("Avid")
            .join("Sibelius")
            .join("Plugins")
            .join("FinaleBridge"))
    }

    #[cfg(target_os = "windows")]
    {
        let appdata = dirs::data_dir().ok_or("Could not resolve Windows APPDATA directory")?;
        Ok(appdata
            .join("Avid")
            .join("Sibelius")
            .join("Plugins")
            .join("FinaleBridge"))
    }
}

#[tauri::command]
async fn convert_musx_score(
    app: tauri::AppHandle,
    musx_path: String,
    preset: String,
) -> Result<ConversionSummary, String> {
    let input_path = PathBuf::from(&musx_path);
    let stem = input_path
        .file_stem()
        .and_then(|s| s.to_str())
        .ok_or("Invalid .musx filename")?;

    let out_dir = input_path
        .parent()
        .unwrap_or_else(|| std::path::Path::new("."))
        .join("FinaleBridge_Output");
    fs::create_dir_all(&out_dir).map_err(|e| e.to_string())?;

    let plugin_dir = detect_sibelius_plugin_dir()?;
    fs::create_dir_all(&plugin_dir).map_err(|e| e.to_string())?;
    let plg_out = plugin_dir.join(format!("Patch_{}.plg", stem));

    let resource_dir = app.path().resource_dir().map_err(|e| e.to_string())?;
    let template_path = resource_dir.join("sibelius-runtime").join("template.plg");

    let sidecar = app
        .shell()
        .sidecar("f2s-engine")
        .map_err(|e| e.to_string())?
        .args([
            musx_path.as_str(),
            "--out-dir",
            out_dir.to_str().unwrap_or("."),
            "--plg-out",
            plg_out.to_str().unwrap_or("Patch.plg"),
            "--template",
            template_path.to_str().unwrap_or("template.plg"),
            "--preset",
            preset.as_str(),
        ]);

    let output = sidecar.output().await.map_err(|e| e.to_string())?;
    if !output.status.success() {
        return Err(String::from_utf8_lossy(&output.stderr).to_string());
    }

    let stdout = String::from_utf8_lossy(&output.stdout);
    let mut final_summary: Option<ConversionSummary> = None;

    for line in stdout.lines() {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(line) {
            if val.get("stage").and_then(|s| s.as_str()) == Some("completed") {
                final_summary = serde_json::from_value(val).ok();
            }
        }
    }

    let summary = final_summary.ok_or("Sidecar finished without returning completion payload")?;

    // Launch the generated .mxl file in the OS default handler (Sibelius)
    let _ = app.shell().open(&summary.mxl_path, None);

    Ok(summary)
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_shell::init())
        .invoke_handler(tauri::generate_handler![convert_musx_score])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
