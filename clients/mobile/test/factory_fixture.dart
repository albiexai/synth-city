import 'dart:convert';
import 'dart:io';

import 'package:synth_mobile/factory_client.dart';

Map<String, dynamic> fixture(String file, String scenario) =>
    jsonDecode(
          File(
            '../../backend/tests/factory/fixtures/v1-p04/$file.json',
          ).readAsStringSync(),
        )[scenario]['response']
        as Map<String, dynamic>;

FactoryResponse ok(Map<String, dynamic> value) =>
    FactoryResponse(200, utf8.encode(jsonEncode(value)));

// Complete, quiet controller evidence, not the absence of newer fields.
Map<String, Object?> quietAttention(DateTime observed) => {
  'reminder_attention_complete': true,
  'reminder_attention': [],
  'automation': {
    'configured_scopes': 0,
    'enabled_scopes': 0,
    'paused_scopes': 0,
    'never_polled_scopes': 0,
    'stale_scopes': 0,
    'intake_eligible_scopes': 0,
    'intake_blocked_scopes': 0,
    'intake_unknown_scopes': 0,
    'runtime': {
      'scheduler_state': 'running',
      'mode': 'normal',
      'observed_at': observed.toUtc().toIso8601String(),
    },
  },
};

/// The admin host report of a 4.8 controller: a healthy host, sampled at [at].
Map<String, Object?> hostReport(DateTime at, [Map<String, Object?> changes = const {}]) => {
  'step_seconds': 1800,
  'readings': [hostPoint(at, 'memory', 'memory', {'free_bytes': 1})],
  'current_readings': [hostDisk('8:1', 'data', '/factory/data', main: true)],
  'current_levels': <Object?>[],
  'current_holds': {'restoring': false, 'held': <Object?>[]},
  'gaps': <Object?>[],
  'gap_teams': <Object?>[],
  'left_out': <String, Object?>{},
  ...changes,
};

/// The controller sends UTC times without a zone.
String hostTime(DateTime at) => at.toUtc().toIso8601String().replaceAll('Z', '');

Map<String, Object?> hostPoint(DateTime at, String key, String kind, Map<String, Object?>? values) => {
  'source_key': key,
  'kind': kind,
  'latest': {'observed_at': hostTime(at), 'values': values},
};

Map<String, Object?> hostDisk(String key, String role, String path, {bool main = false, bool read = true}) => {
  'source_key': key,
  'main': main,
  'folders': [[role, path]],
  'values': read ? {'free_bytes': 1} : null,
};

FactoryResponse hostReply(Map<String, Object?> report, DateTime? date) =>
    FactoryResponse(200, utf8.encode(jsonEncode(report)), date: date);
