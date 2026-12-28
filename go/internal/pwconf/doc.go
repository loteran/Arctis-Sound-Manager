// Package pwconf generates the PipeWire filter-chain configuration ASM
// writes (Sonar EQ chains, the mic chain, the HeSuVi spatial chains, the
// Streamer mode mix) and owns the state files and conf parsing used to
// decide when to regenerate them. It is a byte-for-byte port of
// sonar_to_pipewire.py and its sonar_pw_* helpers; testdata/gen_parity.py
// dumps the Python output that parity_test.go checks against.
//
// Runtime facts (device nodes, settings, LADSPA plugin lookup, external
// sink discovery, graph lookups, bundled HRIR paths, safe-mode flag) come
// in through Env; nothing here runs pw-*, pactl or systemctl.
//
// Numbers in EqBand / EQParams / MicroParams are Python floats: a Python
// caller passing ints would print "Gain = 0" where this prints "Gain = 0.0".
// Dict-shaped inputs (smart_volume, noise_canceling, noise_reduction) are
// pyjson *Object values so state files round-trip exactly.
//
// Coverage of sonar_to_pipewire.py (+ sonar_pw_settings / _eq_blocks /
// _confparse / _hesuvi_graph, stream_mix.py):
//
// Fully ported:
//
//	generate_sonar_eq_conf, _active_conf_8ch, _active_conf_2ch, _bypass_conf,
//	_band_slot_rack, _node_block, _sc4m_node, eq_headroom_db,
//	generate_sonar_micro_conf, _bypass_micro_conf, generate_hesuvi_conf,
//	_downmix_module, _levels_module, generate_stream_mix_conf,
//	sync_stream_mix_conf, generate_virtual_sinks_conf (deprecated: removes
//	the legacy file), _write_conf, _save/_load_eq_state,
//	_save/_load_micro_state, _backup_conf, _regenerate_eq_conf,
//	_regenerate_micro_conf, check_and_fix_stale_configs,
//	ensure_sonar_eq_configs, _ensure_media_pause_on_idle,
//	_purge_duplicate_pipewire_confs, ensure_hrir_materialized,
//	_load_spatial_pct, _load_channel_gains, _spatial_enabled/_auto/_mode,
//	_speaker_mode_gains, _passthrough_level_gains, _hesuvi_boost_db,
//	_hesuvi_gains_segment, every _hesuvi_conf_has_*_drift,
//	_conf_is_outdated, _conf_has_bare_ladspa, _restore_missing_target,
//	_target_already_written, _conf_layout, link_permission_fallback_channels,
//	mark_link_permission_fallback, _sync/_read_output_setting_snapshot,
//	spatial_channels, stream_mix load/save/stream_gain/stream_mix_controls.
//
// Partially ported (orchestrator keeps the rest):
//
//	_resolve_external_output  — Env.PickExternalSink is the pulsectl pick.
//	channel_destination       — Env.ResolveOutputNode is the pw-dump lookup.
//	_ladspa_plugin_ref / _deepfilter_plugin_ref — Env.LadspaRef/DeepFilterRef.
//	regenerate_hesuvi_if_changed — _live_apply_hesuvi is the liveApply hook
//	  (diff + pw-cli set-param stay outside).
//	apply_hrir_choice         — InstallHRIRChoice copies the WAV; the
//	  filter-chain restart and ensure_spatial_eq_links stay outside.
//	apply_spatial_audio_change — only its RegenerateHesuviIfChanged step.
//
// Not ported (runtime / linking): safe-mode enter/restore/recover,
// _restart_filter_chain, ensure_filter_chain_healthy, ensure_*_links,
// release_physical_output_links, ensure_micro_capture_link,
// resolve_micro_input_source, _spatial_eq_target, _auto_spatial_engaged,
// _get_configured_external_output, _note_output_fallback,
// ensure_stream_mix_links, _live_apply_hesuvi, apply_stream_mix,
// diff_filter_conf / diff_hesuvi_controls (sonar_pw_diff.py).
package pwconf
