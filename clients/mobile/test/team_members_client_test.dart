import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

final class _Transport implements FactoryTransport {
  _Transport(this.status, this.data);

  final int status;
  final Object? data;
  final calls = <({Uri uri, String? session})>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    calls.add((uri: uri, session: session));
    return FactoryResponse(status, utf8.encode(jsonEncode(data)));
  }

  @override
  void close() {}
}

void main() {
  final origin = Uri.parse('https://factory.example');
  final unavailable = throwsA(
    isA<FactoryReadException>().having(
      (e) => e.toString(),
      'redacted message',
      'Factory read unavailable.',
    ),
  );

  test('never fetches raw presets into an active HTTP profiler', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    addTearDown(() => server.close(force: true));
    var requests = 0;
    server.listen((request) {
      requests++;
      request.response.close();
    });
    final local = Uri.http('127.0.0.1:${server.port}');
    final previous = HttpClient.enableTimelineLogging;
    addTearDown(() => HttpClient.enableTimelineLogging = previous);
    HttpClient.enableTimelineLogging = true;
    final client = FactoryClient();
    addTearDown(client.close);
    await expectLater(client.teams(local), unavailable);
    await expectLater(client.teamMembers(local, 1), unavailable);
    expect(requests, 0);
  });

  test(
    'projects only member display data and slot identity on one anonymous read',
    () async {
      const sensitiveOptions = {
        'prompt': 'private prompt',
        'session_id': 'private session',
        'profile': 'private profile',
        'aws_region': 'private region',
        'platform': 'bedrock',
        'rogue': {'model': 'wrong model'},
      };
      final transport = _Transport(200, {
        'id': 42,
        'slots': [
          {
            'id': 87,
            'preset_id': 42,
            'position': 0,
            'display_name': 'Ada',
            'role': 'Planner',
            'provider': 'claude-code',
            'charter': 'private charter',
            'bootstrap_prompt': 'private bootstrap',
            'launch_options': {
              ...sensitiveOptions,
              'model': 'primary',
              'bedrock_model': 'secondary',
              'reasoning_effort': 'high',
            },
          },
          {
            'provider': 'not-a-known-harness',
            'launch_options': {'model': ' ', 'bedrock_model': 'fallback'},
          },
          {
            'name': 'not the display name',
            'charter': 'not the role',
            'model': 'not the model',
            'effort': 'not the effort',
            'launch_options': sensitiveOptions,
          },
        ],
      });
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);
      final members = await client.teamMembers(origin, 42);
      expect(transport.calls, [
        (
          uri: origin.resolve('/api/v1/agent-teams/presets/42'),
          session: null,
        ),
      ]);
      expect(
        members.map((m) => (m.name, m.role, m.harness, m.model, m.effort)),
        [
          ('Ada', 'Planner', 'Claude Code', 'primary', 'high'),
          (null, null, null, 'fallback', null),
          (null, null, null, null, null),
        ],
      );
      expect(members.map((member) => member.slotId), [87, null, null]);
      expect(members.clear, throwsUnsupportedError);
    },
  );

  test('only unique slots in the requested team are watchable', () async {
    final client = FactoryClient(
      transport: _Transport(200, {
        'id': 12,
        'leader_slot_id': 68,
        'slots': [
          for (final fields in [
            {'id': 68, 'preset_id': 12},
            {'id': 69, 'preset_id': 13},
            {'id': 70},
            {'id': 71, 'preset_id': 12.0},
            {'id': '72', 'preset_id': 12},
            {'id': 0, 'preset_id': 12},
            {'id': -1, 'preset_id': 12},
            {'id': 73, 'preset_id': 12},
            {'id': 73, 'preset_id': 12},
            {'preset_id': 12, 'position': 1, 'member_id': 68, 'session_id': 68},
          ])
            {'display_name': 'Reviewer', ...fields},
        ],
      }),
    );
    addTearDown(client.close);
    final members = await client.teamMembers(origin, 12);
    expect(members.first.slotId, 68);
    expect(members.skip(1).map((m) => m.slotId), everyElement(isNull));
    expect(members.where((m) => m.name == 'Reviewer'), hasLength(10));
  });

  test('shows the model without exposing its Bedrock provider path', () async {
    const cases = <(String?, String, String?)>[
      (null, 'us.anthropic.claude-opus-5-5', 'claude-opus-5-5'),
      (null, 'openai.gpt-6.2-sol', 'gpt-6.2-sol'),
      ('gpt-6.2-sol', 'eu.anthropic.claude-opus-5-5', 'gpt-6.2-sol'),
      ('openai.gpt-6.2-sol', 'ignored', 'openai.gpt-6.2-sol'),
      (' ', 'apac.meta.llama3.2-v1:0', 'llama3.2-v1:0'),
      (null, 'gpt-6.2-sol', 'gpt-6.2-sol'),
      (null, 'us.anthropic', null),
      (null, 'us.anthropic.', null),
      (null, 'us.anthropic.extra.claude', null),
      (null, 'arn:aws:bedrock:region:account:inference-profile/private', null),
      (null, 'vendor/model', null),
    ];
    final client = FactoryClient(
      transport: _Transport(200, {
        'id': 42,
        'slots': [
          for (final (model, fallback, _) in cases)
            {
              'launch_options': {'model': model, 'bedrock_model': fallback},
            },
        ],
      }),
    );
    addTearDown(client.close);
    final members = await client.teamMembers(origin, 42);
    expect(members.map((member) => member.model), cases.map((c) => c.$3));
  });

  test('recognizes each supported harness without guessing aliases', () async {
    const labels = {
      'claude-code': 'Claude Code',
      'codex-cli': 'Codex CLI',
      'copilot-cli': 'Copilot CLI',
      'opencode-cli': 'OpenCode',
      'pi-cli': 'Pi',
      'muse-cli': 'Muse Code',
      'antigravity-cli': 'Antigravity CLI',
      'codex': null,
    };
    final client = FactoryClient(
      transport: _Transport(200, {
        'id': 2,
        'slots': [
          for (final key in labels.keys) {'provider': key},
        ],
      }),
    );
    addTearDown(client.close);
    expect(
      (await client.teamMembers(origin, 2)).map((m) => m.harness),
      labels.values,
    );
  });

  test('rejects invalid IDs before the request', () async {
    final transport = _Transport(200, {});
    final client = FactoryClient(transport: transport);
    addTearDown(client.close);
    await expectLater(client.teamMembers(origin, 0), unavailable);
    expect(transport.calls, isEmpty);
  });

  test(
    'rejects mismatched presets and malformed rows without leaking data',
    () async {
      for (final body in [
        {'id': 3, 'slots': []},
        {'id': 2},
        {
          'id': 2,
          'slots': ['private slot'],
        },
        {
          'id': 2,
          'slots': [
            {'launch_options': 'private options'},
          ],
        },
        {
          'id': 2,
          'slots': [
            {
              'display_name': {'private': 1},
            },
          ],
        },
      ]) {
        final client = FactoryClient(transport: _Transport(200, body));
        addTearDown(client.close);
        await expectLater(client.teamMembers(origin, 2), unavailable);
      }
    },
  );

  test('preserves shared auth, missing-team and cooldown errors', () async {
    for (final (code, matcher) in [
      (401, throwsA(isA<SignInRequired>())),
      (404, throwsA(isA<UnknownTeam>())),
      (429, throwsA(isA<FactoryRateLimited>())),
      (500, unavailable),
    ]) {
      final transport = _Transport(code, 'private response');
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);
      await expectLater(client.teamMembers(origin, 2), matcher);
      if (code == 429) {
        await expectLater(client.teams(origin), matcher);
        expect(transport.calls, hasLength(1));
      }
    }
  });
}
