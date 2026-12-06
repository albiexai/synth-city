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
