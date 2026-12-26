import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

typedef Json = Map<String, dynamic>;

Json _case(String route, String name, {String version = 'v1-p04'}) {
  final file = File(
    '../../backend/tests/factory/fixtures/$version/$route.json',
  );
  return (jsonDecode(file.readAsStringSync()) as Json)[name] as Json;
}

FactoryResponse _json(Object? value, [int status = 200]) =>
    FactoryResponse(status, utf8.encode(jsonEncode(value)));

final class _Transport implements FactoryTransport {
  _Transport(this.response);

  FactoryResponse response;
  final requests = <({Uri uri, String? auth})>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    requests.add((uri: uri, auth: session));
    return response;
  }

  @override
  void close() {}
}

/// One answer of a v4.7 wire fixture (DP-K1a).
Map<String, dynamic> _v47(String name, String view) {
  final file = File('../../backend/tests/fixtures/v47_wire/$name.json');
  return (jsonDecode(file.readAsStringSync()) as Map<String, dynamic>)[view]
      as Map<String, dynamic>;
}

void main() {
  final origin = Uri.parse('https://factory.example:8443');
  final work = origin.resolve('/api/v1/factory/work-items');
  final unavailable = throwsA(
    isA<FactoryReadException>().having(
      (e) => e.toString(),
      'redacted error',
      'Factory read unavailable.',
    ),
  );

  for (final version in ['v1-p04', 'v1']) {
    test(
      'pages through $version and reads a work detail anonymously',
      () async {
        final first = _case('work-items', 'first_page', version: version);
        final transport = _Transport(_json(first['response']));
        final client = FactoryClient(transport: transport);
        addTearDown(client.close);

        final page = await client.workItems(origin, category: 'all');
        expect(page.total, 132);
        expect(page.items.map((row) => row.id), [132, 131]);
        expect(page.items.first.title, 'Fixture issue 132');
        expect(page.items.first.issue.number, '132');
        expect(page.items.first.teamId, 1);
        expect(page.items.first.teamName, 'Fixture team 1');
        expect(page.items.first.repository, 'fixture/paused');
        expect(page.items.first.owner, 'Owner');
        expect(page.nextCursor, first['response']['next_cursor']);

        transport.response = _json(
          _case('work-items', 'next_page', version: version)['response'],
        );
        final next = await client.workItems(
          origin,
          category: 'all',
          cursor: page.nextCursor,
        );
        expect(next.items.map((row) => row.id), [130, 129]);

        final detail = _case('work-item', 'future_status', version: version);
        transport.response = _json(detail['response']);
        final id = version == 'v1-p04' ? 11 : 10;
        final item = await client.workItem(origin, id);
        expect(item.id, id);
        expect(item.state, 'future_status');
        expect(item.category, 'unknown');
        expect(item.waitingSummary, 'State needs inspection.');
        expect(transport.requests, [
          (uri: work.replace(queryParameters: {'category': 'all'}), auth: null),
          (
            uri: work.replace(
              queryParameters: {'category': 'all', 'cursor': page.nextCursor!},
            ),
            auth: null,
          ),
          (uri: Uri.parse('$work/$id'), auth: null),
        ]);
      },
    );
  }

  test('reads confirmed Work scope independently of tracked rows and the request', () async {
    final body = _case('work-items', 'first_page')['response'] as Json;
    final transport = _Transport(_json(body));
    final client = FactoryClient(transport: transport);
    addTearDown(client.close);
    Future<WorkPage> read() => client.workItems(origin, category: 'all', campaignId: 7);
    expect((await read()).campaign, isNull); // Old server ignored the filter.
    body['filters']['campaign_id'] = 7;
    transport.response = _json({...body, 'campaign': null});
    expect((await read()).campaign, isNull); // Echoing the filter is not proof.
    final campaign = <String, dynamic>{'id': 7, 'selector': 'milestone:release', 'done': 2, 'in_scope': 180};
    transport.response = _json({...body, 'campaign': campaign});
    final scoped = await read();
    expect(transport.requests.last.uri.queryParameters['campaign_id'], '7');
    expect(scoped.campaign!.id, 7);
    expect(scoped.campaign!.selector, 'milestone:release');
    expect(scoped.campaign!.inScope, 180);
    expect(scoped.campaign!.done, 2);
    expect(scoped.total, 132);
    transport.response = _json({...body, 'campaign': {...campaign, 'in_scope': null}});
    expect((await read()).campaign!.inScope, isNull);
    for (final invalid in [
      {...campaign, 'id': 8},
      {...campaign, 'selector': '  '},
      {...campaign, 'in_scope': -1},
      {...campaign}..remove('in_scope'),
      {...campaign, 'done': '2'},
    ]) {
      transport.response = _json({...body, 'campaign': invalid});
      await expectLater(read(), unavailable);
    }
    transport.response = _json({...body, 'campaign': campaign});
    await expectLater(client.workItems(origin, category: 'all'), unavailable);
    body['filters']['campaign_id'] = 8;
    transport.response = _json({...body, 'campaign': campaign});
    await expectLater(read(), unavailable);
    final sent = transport.requests.length;
    await expectLater(client.workItems(origin, category: 'all', campaignId: 0), unavailable);
    expect(transport.requests, hasLength(sent));
  });

  test('preserves opaque cursors, filters and per-read credentials', () async {
    final fixture = _case('work-items', 'attention')['response'] as Json;
    final row = fixture['items'][0] as Json;
    const cursor = ' not/base64+%23?team_id=7&category=all#雪 ';
    fixture['filters']['team_id'] = row['team']['id'];
    fixture['next_cursor'] = cursor;
    fixture['has_more'] = true;
    final transport = _Transport(_json(fixture));
    final consulted = <Uri>[];
    final client = FactoryClient(
      transport: transport,
      credentialSource: (origin) {
        consulted.add(origin);
        return PhoneSession(origin, 'synthetic-${consulted.length}');
      },
    );
    addTearDown(client.close);
    final first = await client.workItems(
      origin,
      category: 'attention',
      teamId: 2,
    );
    transport.response = _json({
      ...fixture,
      'has_more': false,
      'next_cursor': null,
    });
    final last = await client.workItems(
      origin,
      category: 'attention',
      teamId: 2,
      cursor: first.nextCursor,
    );
    expect(last.nextCursor, isNull);
    transport.response = _json({...fixture, 'work_item': row});
    final item = await client.workItem(origin, last.items.single.id);
    expect(consulted, [origin, origin, origin]);
    final requests = transport.requests;
    expect(requests.map((r) => r.auth), [
      'synthetic-1',
      'synthetic-2',
      'synthetic-3',
    ]);
    expect(requests[0].uri.queryParameters, {
      'category': 'attention',
      'team_id': '2',
    });
    expect(requests[1].uri.origin, origin.origin);
    expect(requests[1].uri.path, work.path);
    expect(requests[1].uri.fragment, isEmpty);
    expect(requests[1].uri.queryParameters, {
      'category': 'attention',
      'team_id': '2',
      'cursor': cursor,
    });
    expect(requests[2].uri, Uri.parse('$work/${item.id}'));
  });

  test(
    'uses reported disposition and does not invent optional observations',
    () async {
      final fixture = _case('work-item', 'pending')['response'] as Json;
      final row = fixture['work_item'] as Json;
      row.remove('owner');
      row.remove('waiting');
      row['display_state'] = {'kind': 'waiting', 'dependency_issue_number': 12};
      row['category'] = 'waiting';
      row['item']['issue_number'] =
          9999; // Repository-local, not the Factory ID.
      row['future_observation'] = {'new': true};
      fixture['future_data'] = [false];
      final transport = _Transport(_json(fixture));
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);
      final item = await client.workItem(origin, 1);
      expect(item.id, 1);
      expect(item.issue.number, '9999');
      expect(item.state, 'waiting');
      expect(item.dependencyIssue, 12);
      expect(item.splitProgress, isNull);
      expect(item.category, 'waiting');
      expect(item.owner, isNull);
      expect(item.waitingSummary, isNull);

      final empty = _case('work-items', 'empty')['response'] as Json;
      transport.response = _json(empty);
      final page = await client.workItems(origin, category: 'review');
      expect(page.items, isEmpty);
      expect(page.total, 0);
      expect(page.nextCursor, isNull);
    },
  );

  test(
    'watch uses only a positive owner slot, never the mail member ID',
    () async {
      final fixture = _case('work-item', 'pending')['response'] as Json;
      final row = fixture['work_item'] as Json;
      final transport = _Transport(_json(fixture));
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);
      for (final (slot, expected) in [
        (7, 7),
        (0, null),
        ('7', null),
        (null, null),
      ]) {
        row['owner'] = {'name': 'Reviewer', 'member_id': 3, 'slot_id': slot};
        transport.response = _json(fixture);
        expect((await client.workItem(origin, 1)).ownerSlotId, expected);
      }
    },
  );

  group('GitHub references', () {
    final fixture = _case('work-item', 'pending')['response'] as Json;
    final row = fixture['work_item'] as Json;
    late _Transport transport;
    late FactoryClient client;
    setUp(() {
      transport = _Transport(_json(fixture));
      client = FactoryClient(transport: transport);
      addTearDown(client.close);
    });

    Future<WorkItem> read({
      Object? repository = const {
        'github': {'owner': 'a', 'name': 'b'},
      },
      Object? issue = 1,
      Object? pr = 2,
    }) {
      transport.response = _json({
        ...fixture,
        'work_item': {
          ...row,
          'repository': repository,
          'item': {
            ...row['item'] as Json,
            'issue_number': issue,
            'pr_number': pr,
          },
        },
      });
      return client.workItem(origin, 1);
    }

    test(
      'only validated repository segments determine the destination',
      () async {
        final owner = '9${'A-' * 19}';
        final name = '.r_-${'N' * 96}';
        final item = await read(
          repository: {
            'display_name': 'another/repository',
            'github': {'owner': owner, 'name': name},
          },
          issue: 1234,
          pr: 1240,
        );
        expect(
          item.issue.url.toString(),
          'https://github.com/$owner/$name/issues/1234',
        );
        expect(
          item.pullRequest!.url.toString(),
          'https://github.com/$owner/$name/pull/1240',
        );
        final noPr = await read(pr: null);
        expect(noPr.issue.url.toString(), 'https://github.com/a/b/issues/1');
        expect(noPr.pullRequest, isNull);
      },
    );

    test(
      'malformed repositories leave both numbers readable without links',
      () async {
        for (final repository in [
          null,
          'owner/repo',
          {'display_name': 'display/only'},
          {'github': 'owner/repo'},
          for (final owner in [
            null,
            7,
            '',
            '-a',
            'a_b',
            'ü',
            'a\n',
            'a/b',
            'A' * 40,
          ])
            {
              'github': {'owner': owner, 'name': 'ok'},
            },
          for (final name in [
            null,
            7,
            '',
            '.',
            '..',
            'a/b',
            'a\\b',
            'a%2fb',
            'a?b',
            'a#b',
            ' a',
            'é',
            'a\n',
            'a' * 101,
          ])
            {
              'github': {'owner': 'ok', 'name': name},
            },
        ]) {
          final item = await read(repository: repository);
          expect(item.issue.number, '1');
          expect(item.pullRequest!.number, '2');
          expect(item.issue.url, isNull, reason: '$repository');
          expect(item.pullRequest!.url, isNull, reason: '$repository');
        }
      },
    );

    test('each number must independently be a positive JSON integer', () async {
      for (final bad in [0, -1, 1.0, 2.5, '3', '4/5', true, {}]) {
        final expectedText = bad is num || bad is String ? '$bad' : null;
        final badIssue = await read(issue: bad);
        expect(badIssue.issue.number, expectedText);
        expect(badIssue.issue.url, isNull);
        expect(
          badIssue.pullRequest!.url.toString(),
          'https://github.com/a/b/pull/2',
        );
        final badPr = await read(pr: bad);
        expect(badPr.pullRequest!.number, expectedText);
        expect(badPr.pullRequest!.url, isNull);
        expect(badPr.issue.url.toString(), 'https://github.com/a/b/issues/1');
      }
      final noIssue = await read(issue: null);
      expect(noIssue.issue.number, isNull);
      expect(noIssue.issue.url, isNull);
    });
  });

  test(
    'refuses cleartext credentials for both work reads before transport',
    () async {
      final transport = _Transport(const FactoryResponse(401, []));
      final client = FactoryClient(
        transport: transport,
        credentialSource: (_) => PhoneSession(origin, 'synthetic'),
      );
      addTearDown(client.close);
      final remote = Uri.parse('http://factory.example');
      await expectLater(client.workItems(remote, category: 'all'), unavailable);
      await expectLater(client.workItem(remote, 1), unavailable);
      expect(transport.requests, isEmpty);
    },
  );

  test(
    '401 requires sign-in; only a detail 404 means the item is gone',
    () async {
      final missing = _case('errors', 'missing_work_item');
      final invalid = _case('errors', 'invalid_cursor');
      final transport = _Transport(_json('private', 401));
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);
      Future<WorkPage> list() => client.workItems(origin, category: 'all');
      Future<WorkItem> item() => client.workItem(origin, 9999);
      await expectLater(list(), throwsA(isA<SignInRequired>()));
      await expectLater(item(), throwsA(isA<SignInRequired>()));
      transport.response = _json(
        missing['response'],
        missing['http_status'] as int,
      );
      await expectLater(list(), unavailable);
      await expectLater(item(), throwsA(isA<WorkItemGone>()));
      transport.response = _json(
        invalid['response'],
        invalid['http_status'] as int,
      );
      await expectLater(list(), unavailable);
      transport.response = _json('private', 503);
      await expectLater(item(), unavailable);
    },
  );

  test(
    'rejects incompatible lists, cursors and mismatched filter identity',
    () async {
      final fixture = _case('work-items', 'queued')['response'] as Json;
      final row = fixture['items'][0] as Json;
      final filters = {...fixture['filters'] as Json, 'team_id': 2};
      final valid = {...fixture, 'filters': filters};
      final transport = _Transport(_json(valid));
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);
      for (final change in [
        {'schema_version': 2},
        {'generated_at': 'invalid'},
        {'items': null},
        {'total': -1},
        {'has_more': true, 'next_cursor': null},
        {'has_more': true, 'next_cursor': ''},
        {'has_more': false, 'next_cursor': 'unexpected'},
        {
          'filters': {...filters, 'category': 'all'},
        },
        {
          'filters': {...filters, 'team_id': 1},
        },
        {
          'items': [
            row,
            {
              ...row,
              'team': {'id': 1, 'name': 'Other'},
            },
          ],
        },
        {
          'items': [
            row,
            {...row, 'category': 'finished'},
          ],
        },
      ]) {
        transport.response = _json({...valid, ...change});
        await expectLater(
          client.workItems(origin, category: 'queued', teamId: 2),
          unavailable,
        );
      }
    },
  );

  test(
    'rejects incompatible details instead of displaying the wrong item',
    () async {
      final fixture = _case('work-item', 'pending')['response'] as Json;
      final row = fixture['work_item'] as Json;
      final item = row['item'] as Json;
      final transport = _Transport(_json(fixture));
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);
      for (final response in [
        _json({...fixture, 'schema_version': '1'}),
        _json({...fixture}..remove('work_item')),
        for (final bad in [
          {
            'item': {...item, 'id': 2, 'issue_number': 1},
          },
          {
            'item': {...item}..remove('issue_title'),
          },
          {
            'display_state': {'kind': false},
          },
          {'owner': 'secret'},
        ])
          _json({
            ...fixture,
            'work_item': {...row, ...bad},
          }),
        const FactoryResponse(200, [0xff]),
      ]) {
        transport.response = response;
        await expectLater(client.workItem(origin, 1), unavailable);
      }
    },
  );

  test('reads the v4.7 Work pages of one campaign', () async {
    // In scope (null is unknown), done, and the state and category of each row.
    for (final (name, inScope, done, rows) in [
      ('unread_repository', null, 0, <(String, String)>[]),
      ('before_first_reading', null, 0, [('dispatched', 'active')]),
      (
        'finished_with_uncertain',
        2,
        2,
        [('merged', 'finished'), ('merged', 'finished')],
      ),
      ('held_item', 2, 0, [('pending', 'queued')]),
      ('not_started_with_reason', 2, 0, <(String, String)>[]),
    ]) {
      final client = FactoryClient(
        transport: _Transport(_json(_v47(name, 'work'))),
      );
      addTearDown(client.close);

      final page = await client.workItems(
        origin,
        category: 'all',
        campaignId: 1,
      );
      expect(
        (page.campaign!.inScope, page.campaign!.done),
        (inScope, done),
        reason: name,
      );
      expect(
        [for (final row in page.items) (row.state, row.category)],
        rows,
        reason: name,
      );
    }
  });
}
