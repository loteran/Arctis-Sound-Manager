// Package sonarrt is the runtime half of sonar_to_pipewire.py (and of
// sonar_pw_confparse / sonar_pw_diff / stream_mix) that go/internal/pwconf
// leaves to the orchestrator: the filter-chain safe mode and its restarts,
// the boot/attach health check, every "ASM owns this link" pass
// (EQ → HeSuVi / downmix / levels / device, the last hop into the
// headset and the external Output sink, the micro capture, the Streamer
// mix), the Auto Spatial debounce, the Output channel's absent-sink grace
// window, live HeSuVi apply, the HRIR / Spatial Audio apply paths, the conf
// diffs that decide live-apply vs restart, and the LADSPA plugin lookup
// with container staging (pwconf.Env's LadspaRef / DeepFilterRef hooks).
//
// Commands go through pw.Tools (Runner + Clock: same argv, timeouts and
// sleeps as the Python), service actions through Services (sc.restart /
// start / is_active / nrestarts / detect_init; *svc.Controller via
// ControllerServices). testdata/gen_parity.py records the Python against
// scripted fakes; parity_test.go replays it.
//
// Coverage:
//
// Fully ported: reset_filter_chain_safe_mode, is_filter_chain_safe_mode_armed,
// _restore_disabled_configs, clear_safe_mode_and_restore,
// maybe_recover_from_safe_mode, _enter_filter_chain_safe_mode,
// _current_env_versions, _poll_filter_chain_stable, _restart_filter_chain,
// _dinit_crash_loop_settled, ensure_filter_chain_healthy, apply_hrir_choice,
// regenerate_hesuvi_if_changed(live_apply) (with pwconf),
// apply_spatial_audio_change, _live_apply_hesuvi, _auto_spatial_engaged,
// ensure_spatial_eq_links, _spatial_eq_target, _node_in_graph,
// channel_destination (graph lookup half), _get_configured_external_output,
// _note_output_fallback, ensure_physical_output_links,
// release_physical_output_links, resolve_micro_input_source,
// ensure_micro_capture_link, ensure_stream_mix_links, apply_stream_mix,
// stream_mix_controls (ordered), diff_filter_conf, _ladspa_control_diff,
// diff_hesuvi_controls, _ladspa_plugin_ref, _ladspa_plugin_available,
// _deepfilter_plugin_ref, system_deps_checker._find_ladspa_plugin /
// _find_best_deepfilter_ladspa / _host_ladspa_files / _ladspa_search_dirs,
// bug_reporter._detect_container_env, container.host_exec,
// hrir_catalog.package_hrir_path, the pulsectl pick of
// _resolve_external_output.
//
// Known deviations (inputs ASM never produces):
//   - regex \d and \w are ASCII here (Python: Unicode digits / word chars);
//   - a float() ValueError inside diff_hesuvi_controls during a live apply
//     propagates out of apply_spatial_audio_change in Python; here the
//     change is treated as structural (restart). The diff functions
//     themselves return it as ErrFloat;
//   - host LADSPA listing output that is not UTF-8 raises in Python; here
//     it counts as an empty listing.
package sonarrt
