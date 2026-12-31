import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter/foundation.dart' show kDebugMode;
import 'package:flutter/widgets.dart'
    show AppLifecycleState, WidgetsBinding, WidgetsBindingObserver;

import 'controller_version.dart';

part 'attention_models.dart';
part 'campaign_models.dart';
part 'host_status.dart';
part 'retrospective_models.dart';
part 'supervisor_control.dart';
part 'supervisor_session.dart';
part 'supervisor_terminal.dart';
part 'team_models.dart';
part 'terminal_watch.dart';
part 'work_items.dart';

const _maxResponseBytes = 1024 * 1024;
const _maxRefusalBytes = 8192;
const _readTimeout = Duration(seconds: 15);
const _controlBodyTimeout = Duration(seconds: 2);

/// An opaque phone session always travels with the origin that issued it.
final class PhoneSession {
  PhoneSession(Uri issuer, String token, {this.control})
    : origin = FactoryClient.parseOrigin(issuer.toString()),
      _token = token {
    if (!FactoryClient.allowsRead(origin) ||
        token.isEmpty ||
        token.length > 8192 ||
        _invalid.hasMatch(token)) {
      throw const FactoryReadException();
    }
  }

  static final _invalid = RegExp(r'[^\x21-\x7e]');
  final Uri origin;
  final String _token;

  /// The factory's answer for this session: may this phone control the user's
  /// Supervisor. Null when the factory gives no answer (older than 4.7). It is
  /// not stored: the app reads it again each time it takes a session.
  final bool? control;

  PhoneSession withControl(bool? control) =>
      PhoneSession(origin, _token, control: control);

  String tokenFor(Uri target) {
    if (target.userInfo.isNotEmpty || target.origin != origin.origin) {
      throw const FactoryReadException();
    }
    return _token;
  }
}

typedef CredentialSource = FutureOr<PhoneSession?> Function(Uri origin);

/// POST is limited to authentication, never factory operations.
enum AuthPost {
  start('/api/v1/auth/github/device/start'),
  poll('/api/v1/auth/github/device/poll'),
  signOut('/api/v1/auth/sign-out');

  const AuthPost(this.path);
  final String path;
}

abstract interface class FactoryTransport {
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  });
  void close();
}

final class FactoryResponse {
  const FactoryResponse(this.statusCode, this.body, {this.retryAfter, this.date});

  final int statusCode;
  final List<int> body;
  final String? retryAfter;

  /// The time of the controller, from the Date header.
  final DateTime? date;

  Duration retryDelay(DateTime now) =>
      _retryDeadline(retryAfter, now.toUtc()).difference(now);

  // Only surface a short machine-readable reason, never arbitrary error text.
  static final _code = RegExp(r'^[a-zA-Z][a-zA-Z0-9_.-]{0,95}$');
  String? get detailCode {
    if (body.isNotEmpty && body.length <= _maxRefusalBytes) {
      try {
        final value = jsonDecode(utf8.decode(body));
        if (value case {'detail': final String code} ||
            {'detail': {'code': final String code}}) {
          if (_code.hasMatch(code)) return code;
        }
      } on FormatException {
        // The status alone is sufficient, including for non-JSON gateways.
      }
    }
    return null;
  }
}

class FactoryReadException implements Exception {
  const FactoryReadException();

  @override
  String toString() => 'Factory read unavailable.';
}

final class SignInRequired extends FactoryReadException {
  const SignInRequired();

  @override
  String toString() => 'Sign-in required.';
}

final class ReadForbidden extends FactoryReadException {
  const ReadForbidden(this.code);

  final String? code;
  String get message => code == null ? 'Not allowed' : 'Not allowed · $code';
}

final class FactoryRateLimited extends FactoryReadException {
  const FactoryRateLimited(this.retryAt);

  final DateTime retryAt;

  @override
  String toString() => 'Factory read rate limited.';
}

typedef _Json = Map<String, Object?>;
typedef _Envelope = ({_Json data, DateTime generatedAt});

enum SchedulerState { running, stopped, unknown }

enum AutomationMode { normal, recoveryOnly, unknown }

final class OverviewAutomation {
  const OverviewAutomation._(
    this.scheduler,
    this.mode,
    this.eligible,
    this.configured,
  );

  final SchedulerState scheduler;
  final AutomationMode mode;
  final int? eligible;
  final int? configured;

  static OverviewAutomation _decode(Object? value) {
    final summary = value is _Json ? value : null;
    final raw = summary?['runtime'];
    final runtime = raw is _Json ? raw : null;
    final scheduler = switch (runtime?['scheduler_state']) {
      'running' => SchedulerState.running,
      'stopped' => SchedulerState.stopped,
      _ => SchedulerState.unknown,
    };
    final mode = switch (runtime?['mode']) {
      'normal' => AutomationMode.normal,
      'recovery_only' => AutomationMode.recoveryOnly,
      _ => AutomationMode.unknown,
    };
    int? count(Object? n) => n is int && n >= 0 ? n : null;
    final configured = count(summary?['configured_scopes']);
    var eligible = count(summary?['intake_eligible_scopes']);
    if (eligible != null &&
        ((configured != null && eligible > configured) ||
            (eligible > 0 &&
                (scheduler == SchedulerState.stopped ||
                    mode == AutomationMode.recoveryOnly)))) {
      eligible = null;
    }
    return OverviewAutomation._(scheduler, mode, eligible, configured);
  }
}

final class Overview {
  Overview._(
    this.generatedAt,
    Map<String, int> counts,
    this.automation,
    this.attentionPreview,
  ) : counts = Map.unmodifiable(counts);

  final DateTime generatedAt;
  final Map<String, int> counts;
  final OverviewAutomation automation;
  final AttentionPreview attentionPreview;

  static const _categories = [
    'total',
    'attention',
    'review',
    'active',
    'queued',
    'waiting',
    'deferred',
    'split',
    'finished',
    'unknown',
  ];

  static Map<String, int> _decodeCounts(Object? raw) {
    if (raw is! Map<String, dynamic>) throw const FactoryReadException();
    final counts = <String, int>{};
    for (final category in _categories) {
      // Older controllers can omit these counts.
      if ((category == 'split' ||
              category == 'waiting' ||
              category == 'deferred') &&
          !raw.containsKey(category)) {
        counts[category] = 0;
        continue;
      }
      final Object? value = raw[category];
      if (value is! int || value < 0) throw const FactoryReadException();
      counts[category] = value;
    }
    return counts;
  }

  static Overview _decode(_Envelope envelope) {
    final counts = _decodeCounts(envelope.data['counts']);
    final automation = OverviewAutomation._decode(envelope.data['automation']);
    return Overview._(
      envelope.generatedAt,
      counts,
      automation,
      _overviewAttention(envelope, automation),
    );
  }
}

// DateTime.parse alone interprets missing offsets using the device's time
// zone and silently carries overflowing months, days and times forward.
final _instant = RegExp(
  r'^(\d{4})-(\d{2})-(\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d'
  r'(?:\.\d+)?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?$',
);

DateTime _parseInstant(Object? value, {bool allowNaiveUtc = false}) {
  if (value is! String) throw const FactoryReadException();
  final match = _instant.firstMatch(value);
  if (match == null || (match[4] == null && !allowNaiveUtc)) {
    throw const FactoryReadException();
  }
  final month = int.parse(match[2]!);
  final day = int.parse(match[3]!);
  final date = DateTime.utc(int.parse(match[1]!), month, day);
  if (date.month != month || date.day != day) {
    throw const FactoryReadException();
  }
  return DateTime.parse(match[4] == null ? '${value}Z' : value);
}

typedef FactoryAuthStatus = ({bool enabled, bool deviceFlow, String instanceId});

final class FactoryClient {
  FactoryClient({
    FactoryTransport? transport,
    CredentialSource? credentialSource,
    DateTime Function()? now,
  }) : _transport = transport ?? _IoTransport(),
       _credentialSource = credentialSource ?? _noCredential,
       now = now ?? DateTime.now;

  final FactoryTransport _transport;
  CredentialSource _credentialSource;
  void Function()? _onUnauthorized;

  // Each selection has its own source. A late refusal from a previous
  // selection must never revoke a replacement session at the same origin.
  void selectAccess(CredentialSource source, {void Function()? onUnauthorized}) {
    // A Supervisor socket never outlives the access that opened it.
    _endSupervisorWatches();
    _credentialSource = source;
    _onUnauthorized = onUnauthorized;
  }

  /// The clock for this client's read deadlines and screen refresh decisions.
  final DateTime Function() now;
  final _retryAt = <Uri, DateTime>{};
  final _watches = <_TerminalWatch>{};
  final _supervisorWatches = <_SupervisorConnection>{};
  bool _closed = false;

  static PhoneSession? _noCredential(Uri _) => null;

  // Validate the text before Uri parsing can normalize away dot segments,
  // escapes, empty userinfo, or a backslash. A single root slash is harmless.
  static final _origin = RegExp(
    r'^https?://(?:\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]+))?/?$',
    caseSensitive: false,
  );

  static Uri parseOrigin(String raw) {
    const invalid = FormatException(
      'Enter an HTTP or HTTPS controller origin.',
    );
    final input = raw.trim();
    final match = _origin.firstMatch(input);
    if (match == null) throw invalid;
    final portText = match[1];
    if (portText != null) {
      final port = int.tryParse(portText);
      if (port == null || port < 1 || port > 65535) throw invalid;
    }
    final uri = Uri.tryParse(input);
    if (uri == null || uri.host.isEmpty) throw invalid;
    return uri.replace(path: '');
  }

  Future<Overview> overview(Uri origin) async =>
      Overview._decode(await _read(origin, '/api/v1/factory/overview'));

  Future<void> health(Uri origin) async {
    // Nothing else in the public health response belongs in the list.
    final response = await _request(origin, '/health');
    if (response.statusCode != HttpStatus.ok) throw const FactoryReadException();
  }

  Future<ControllerVersion> controllerVersion(Uri origin) async {
    try {
      final health = await _getJson(origin, '/health');
      return ControllerVersion.read(health['version']);
    } on FactoryReadException {
      // Public metadata cannot sign out a user or make the factory unavailable.
      return ControllerVersion.unknown;
    }
  }

  // List reads and removal never borrow the selected tab's credential or
  // change its identity. The session itself supplies the only destination.
  Future<({int attention, int review})> factoryCounts(PhoneSession session) async {
    final response = await _request(
      session.origin, '/api/v1/factory/overview', candidate: session,
    );
    try {
      if (_decodeJson(response) case {
        'schema_version': 1,
        'counts': {'attention': final int attention, 'review': final int review},
      } when attention >= 0 && review >= 0) {
        return (attention: attention, review: review);
      }
    } on FormatException {
      throw const FactoryReadException();
    }
    throw const FactoryReadException();
  }

  Future<void> signOut(PhoneSession session) async {
    _admins.remove(session.origin.origin);
    await _request(
      session.origin, AuthPost.signOut.path,
      route: AuthPost.signOut, post: const {}, candidate: session,
    );
  }

  static final _nonDisplayText = RegExp(r'[\p{C}\u2028\u2029]', unicode: true);

  /// Project the public status response to its display label only. Older
  /// instances without name_configured use the web header's hostname fallback.
  Future<String?> factoryName(Uri origin) async {
    final status = await _getJson(origin, '/api/v1/status');
    final instance = status['instance'];
    if (instance is! _Json) return null;
    final configured = instance['name_configured'] ?? false;
    if (configured is! bool) return null;
    final value = instance[configured ? 'name' : 'short_hostname'];
    if (value is! String || _nonDisplayText.hasMatch(value)) return null;
    final label = value.trim();
    return label.isEmpty ? null : label;
  }

  static const _teamsPath = '/api/v1/agent-teams/presets';

  Future<List<TeamPreset>> teams(Uri origin) async =>
      TeamPreset._roster(await _getJson(origin, _teamsPath));

  /// The teams that the signed-in user directs.
  Future<Set<int>> directedTeams(Uri origin) async {
    final me = await _getJson(origin, '/api/v1/auth/me');
    return _expect<List<Object?>>(
      me['directed_preset_ids'],
    ).map(_positiveId).toSet();
  }

  Future<HostStatus> hostStatus(Uri origin) async {
    final FactoryResponse response;
    try {
      response = await _request(origin, '/api/v1/health/host');
    } on ReadForbidden {
      _admins.remove(origin.origin); // no more reads until [authMe] names an admin again
      rethrow;
    }
    if (response.statusCode == HttpStatus.notFound) {
      return const HostStatus._(supported: false);
    }
    final HostStatus status;
    final List<int> waiting;
    try {
      (status, waiting) = HostStatus._decode(_decodeJson(response), response.date);
    } on FormatException {
      throw const FactoryReadException();
    } on TypeError {
      throw const FactoryReadException();
    }
    if (waiting.isEmpty) return status;
    var names = const <int, String>{};
    try {
      names = {for (final team in await teams(origin)) team.id: team.name};
    } on SignInRequired {
      rethrow;
    } on FactoryReadException {
      // A team without a readable name shows its number.
    }
    return status._withTeams([for (final id in waiting) names[id] ?? 'Team #$id']);
  }

  Future<List<TeamRepository>> teamRepositories(Uri origin, int presetId) async =>
      TeamRepository._list(
        await _getJson(origin, '$_teamsPath/$presetId/github-scopes'),
        presetId,
      );

  Future<SupervisorLaunchOptions> launchOptions(
    Uri origin,
    int presetId,
    String provider,
  ) async => SupervisorLaunchOptions._decode(
    await _getJson(
      origin,
      '$_supervisorPath/launch-options',
      query: {'preset_id': '$presetId', 'provider': provider},
    ),
  );

  Future<List<TeamMember>> teamMembers(Uri origin, int presetId) async {
    if (presetId <= 0) throw const FactoryReadException();
    return TeamMember._members(
      await _getJson(
        origin,
        '$_teamsPath/$presetId',
        notFound: const UnknownTeam(),
      ),
      presetId,
    );
  }

  Future<TeamSummary> teamSummary(Uri origin, int id) async {
    if (id <= 0) throw const FactoryReadException();
    return TeamSummary._decode(
      await _getJson(
        origin,
        '$_teamsPath/$id/summary',
        notFound: const UnknownTeam(),
      ),
      id,
      now(),
    );
  }

  Future<CampaignPage> campaigns(
    Uri origin, {
    required CampaignFilter status,
    int? teamId,
    String? cursor,
    int limit = 25,
  }) async {
    if (limit < 1 || limit > 100) throw const FactoryReadException();
    if (teamId != null && teamId <= 0) throw const FactoryReadException();
    final envelope = await _read(
      origin,
      '/api/v1/factory/campaigns',
      allowNaiveUtc: true,
      notFound: teamId == null ? null : const UnknownTeam(),
      query: {
        'status': status.name,
        'limit': '$limit',
        if (teamId != null) 'team_id': '$teamId',
        if (cursor != null) 'cursor': cursor,
      },
    );
    return CampaignPage._decode(envelope.data, status);
  }

  Future<CampaignHealth> campaignHealth(Uri origin, Campaign campaign) async {
    // The health route can start a live snapshot build for unfinished campaigns.
    if (campaign.status != CampaignStatus.finished) {
      throw const FactoryReadException();
    }
    return CampaignHealth._decode(
      await _getJson(origin, '/api/v1/factory/campaigns/${campaign.id}/health'),
      campaign.id,
    );
  }

  Future<CampaignPace?> campaignPace(Uri origin, Campaign campaign) async {
    if (campaign.status != CampaignStatus.finished) {
      throw const FactoryReadException();
    }
    return CampaignPace._decode(
      await _getJson(
        origin,
        '/api/v1/agent-teams/campaigns/${campaign.id}/pace-summary',
      ),
    );
  }

  static const _workPath = '/api/v1/factory/work-items';

  // The controller counts the entire filtered result before paging the rows.
  Future<Map<String, int>> campaignWorkCounts(Uri origin, Campaign campaign) async {
    final envelope = await _read(
      origin,
      _workPath,
      query: {'category': 'all', 'campaign_id': '${campaign.id}', 'limit': '1'},
    );
    final data = envelope.data;
    final filters = _expect<_Json>(data['filters']);
    final scope = WorkCampaign._decode(data['campaign'], campaign.id);
    if (scope == null ||
        scope.selector != campaign.selector ||
        filters['category'] != 'all' ||
        _positiveId(filters['campaign_id']) != campaign.id ||
        filters['team_id'] != null) {
      throw const FactoryReadException();
    }
    final counts = Overview._decodeCounts(data['counts']);
    if (_count(data['total']) != counts['total']) {
      throw const FactoryReadException();
    }
    return Map.unmodifiable(counts);
  }

  Future<WorkPage> workItems(
    Uri origin, {
    required String category,
    int? teamId,
    int? campaignId,
    String? cursor,
  }) async {
    if (teamId != null && teamId <= 0) throw const FactoryReadException();
    if (campaignId != null && campaignId <= 0) throw const FactoryReadException();
    final envelope = await _read(
      origin,
      _workPath,
      notFound: teamId != null && campaignId == null ? const UnknownTeam() : null,
      query: {
        'category': category,
        if (teamId != null) 'team_id': '$teamId',
        if (campaignId != null) 'campaign_id': '$campaignId',
        if (cursor != null) 'cursor': cursor,
      },
    );
    return WorkPage._decode(envelope.data, category, teamId, campaignId);
  }

  Future<WorkItem> workItem(Uri origin, int id) async {
    if (id <= 0) throw const FactoryReadException();
    final envelope = await _read(
      origin,
      '$_workPath/$id',
      notFound: const WorkItemGone(),
    );
    final item = WorkItem._decode(envelope.data['work_item']);
    if (item.id != id) throw const FactoryReadException();
    return item;
  }

  /// Transport policy for a controller address validated by [parseOrigin].
  static bool allowsRead(Uri base) =>
      base.scheme == 'https' ||
      (kDebugMode && base.scheme == 'http' && base.host == '127.0.0.1');

  Stream<TerminalWatchEvent> watchTerminal(
    Uri origin, {
    required int teamId,
    required int slotId,
  }) => _TerminalWatch(this, origin, teamId, slotId).events.stream;

  Future<List<SupervisorSession>> supervisorSessions(Uri origin) async {
    final response = await _request(origin, _supervisorPath);
    _refuseWithoutSignIn(response);
    try {
      return List.unmodifiable(
        _expect<List<Object?>>(
          _decodeBody(response),
        ).map(SupervisorSession._decode),
      );
    } on FormatException {
      throw const FactoryReadException();
    }
  }

  Future<SupervisorSession> supervisorSession(Uri origin, int id) async {
    if (id <= 0) throw const FactoryReadException();
    final session = SupervisorSession._decode(
      await _getJson(
        origin,
        '$_supervisorPath/$id',
        notFound: const SupervisorSessionGone(),
        check: _refuseWithoutSignIn,
      ),
    );
    if (session.id != id) throw const FactoryReadException();
    return session;
  }

  Future<TerminalTicket> supervisorTicket(
    Uri origin,
    int id, {
    required SupervisorPurpose purpose,
  }) async {
    if (id <= 0) throw const FactoryReadException();
    final grant = await _getJson(
      origin,
      '$_supervisorPath/$id/terminal-ticket',
      query: {'purpose': purpose.name},
      check: _refuseWithoutSignIn,
    );
    final token = grant['token'];
    if (token is! String || !_grantToken.hasMatch(token)) {
      throw const FactoryReadException();
    }
    return TerminalTicket._(token);
  }

  static void _refuseWithoutSignIn(FactoryResponse response) {
    if (response.statusCode == HttpStatus.conflict &&
        response.detailCode == 'supervisor_sessions_require_signin') {
      throw const SupervisorNeedsSignIn();
    }
  }

  /// The team's Supervisor session: the user's own running one, then a running
  /// one that the user watches, then the user's own latest ended one.
  Future<SupervisorSession?> teamSupervisor(Uri origin, int teamId) async {
    // The controller lists the newest session first.
    final team = (await supervisorSessions(
      origin,
    )).where((s) => s.presetId == teamId);
    final running = team.where((s) => s.state == SupervisorState.running);
    bool own(SupervisorSession s) => s.role == SupervisorRole.type;
    final chosen =
        running.where(own).firstOrNull ??
        running.firstOrNull ??
        team.where(own).firstOrNull;
    return chosen == null ? null : supervisorSession(origin, chosen.id);
  }

  /// Watch a Supervisor. Cancel the subscription when the screen is left.
  Stream<SupervisorTerminalEvent> watchSupervisor(
    Uri origin,
    int id, {
    Duration silence = const Duration(seconds: 60),
  }) => _SupervisorConnection(
    this,
    origin,
    id,
    SupervisorPurpose.watch,
    silence,
  ).events.stream;

  /// Type to a Supervisor, on a new socket with its own one-use ticket. It
  /// starts when its events have a listener. Cancel that to stop typing.
  SupervisorTyping typeSupervisor(
    Uri origin,
    int id, {
    Duration silence = const Duration(seconds: 60),
  }) => SupervisorTyping._(
    _SupervisorConnection(this, origin, id, SupervisorPurpose.type, silence),
  );

  void _endSupervisorWatches() {
    for (final watch in _supervisorWatches.toList()) {
      watch.stop();
    }
  }

  Future<_Envelope> _read(
    Uri origin,
    String path, {
    Map<String, String>? query,
    FactoryReadException? notFound,
    bool allowNaiveUtc = false,
  }) async {
    final data = await _getJson(origin, path, query: query, notFound: notFound);
    if (data['schema_version'] is! int || data['schema_version'] != 1) {
      throw const FactoryReadException();
    }
    return (
      data: data,
      generatedAt: _parseInstant(
        data['generated_at'],
        allowNaiveUtc: allowNaiveUtc,
      ),
    );
  }

  /// Time remaining on this factory's shared read cooldown.
  Duration retryIn(Uri origin) => _retryAt.isEmpty
      ? Duration.zero
      : _remainingBackoff(parseOrigin(origin.toString()));

  Duration _remainingBackoff(Uri base) {
    final deadline = _retryAt[base];
    if (deadline == null) return Duration.zero;
    final remaining = deadline.difference(now());
    if (remaining > Duration.zero) return remaining;
    _retryAt.remove(base);
    return Duration.zero;
  }

  void _respectBackoff(Uri base) {
    if (_remainingBackoff(base) > Duration.zero) {
      throw FactoryRateLimited(_retryAt[base]!);
    }
  }

  Future<_Json> _getJson(
    Uri origin,
    String path, {
    Map<String, String>? query,
    FactoryReadException? notFound,
    void Function(FactoryResponse)? check,
  }) async {
    final response = await _request(origin, path, query: query);
    check?.call(response);
    if (notFound != null && response.statusCode == HttpStatus.notFound) {
      throw notFound;
    }
    try {
      return _decodeJson(response);
    } on FormatException {
      throw const FactoryReadException();
    }
  }

  static final _instanceId = RegExp(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
    caseSensitive: false,
  );

  static String? parseInstanceId(Object? value) =>
      value is String && _instanceId.hasMatch(value) ? value.toLowerCase() : null;

  Future<FactoryAuthStatus?> authStatus(Uri origin) async {
    final response = await _request(origin, '/api/v1/auth/status');
    if (response.statusCode == HttpStatus.notFound) return null;
    if (_decodeJson(response) case {
      'signin_enabled': final bool enabled,
      'device_flow_enabled': final bool deviceFlow,
      'instance_id': final String id,
    }) {
      final instanceId = parseInstanceId(id);
      if (instanceId != null) {
        return (enabled: enabled, deviceFlow: deviceFlow, instanceId: instanceId);
      }
    }
    throw const FormatException('Unsupported factory identity');
  }

  // Verify a candidate in isolation. It is not yet a credential for normal
  // reads and cannot survive process death before identity confirmation.
  // Kept from [authMe]: the app reads it each time it takes a session.
  final _admins = <String>{};

  /// Only an admin may read the host report. The app asks for no one else.
  bool isAdmin(Uri origin) => _admins.contains(origin.origin);

  Future<({String? instanceId, String? name, ControllerVersion version, bool? supervisorControl})> authMe(
    PhoneSession candidate,
  ) async {
    final response = await _request(
      candidate.origin, '/api/v1/auth/me', candidate: candidate,
    );
    final identity = _decodeJson(response);
    final id = identity['instance_id'];
    final name = identity['factory_name'];
    final control = identity['supervisor_control'];
    identity['role'] == 'admin'
        ? _admins.add(candidate.origin.origin)
        : _admins.remove(candidate.origin.origin);
    return (
      instanceId: parseInstanceId(id),
      supervisorControl: control is bool ? control : null,
      version: ControllerVersion.read(identity['controller_version']),
      name: name is String && name.trim().isNotEmpty && name.length <= 128 &&
          !_nonDisplayText.hasMatch(name) ? name.trim() : null,
    );
  }

  Future<FactoryResponse> postAuth(
    Uri origin,
    AuthPost route, {
    Map<String, Object?> body = const {},
  }) => _request(origin, route.path, route: route, post: body);

  Future<FactoryResponse> _request(
    Uri origin,
    String path, {
    Map<String, String>? query,
    AuthPost? route,
    Map<String, Object?>? post,
    PhoneSession? candidate,
    FactoryTransport? transport,
    void Function()? beforeSend,
  }) async {
    if (_closed) throw const FactoryReadException();
    try {
      final base = parseOrigin(origin.toString());
      if (!allowsRead(base)) throw const FactoryReadException();
      final polling = route == AuthPost.poll;
      // Removal attempts revocation even when observation reads are paused.
      final checkBackoff = !polling && route != AuthPost.signOut;
      if (checkBackoff) _respectBackoff(base);
      final source = _credentialSource;
      final public = path == '/health' || path == '/api/v1/auth/status' ||
          route == AuthPost.start || polling;
      final credential = public ? null : candidate ??
          await Future<PhoneSession?>.sync(() => source(base)).timeout(_readTimeout);
      if (_closed || (route == AuthPost.signOut && credential == null)) {
        throw const FactoryReadException();
      }
      // Test the final destination, not just the address used for lookup.
      final uri = base.replace(path: path, queryParameters: query);
      if (checkBackoff) _respectBackoff(base);
      if (!identical(source, _credentialSource)) throw const FactoryReadException();
      beforeSend?.call();
      final response = await (transport ?? _transport).request(
        uri,
        session: credential?.tokenFor(uri),
        post: post,
      );
      if (_closed) throw const FactoryReadException();
      // Only a signed read can invalidate the selected credential.
      if (response.statusCode == HttpStatus.unauthorized && credential != null &&
          candidate == null && identical(source, _credentialSource)) {
        _onUnauthorized?.call();
      }
      // The device poller owns slow_down, not the shared read cooldown.
      if (!polling) _checkReadStatus(base, response);
      return response;
    } on FactoryReadException {
      rethrow;
    } on Exception {
      // Request and codec exceptions may contain credentials or response data.
      throw const FactoryReadException();
    }
  }

  void _checkReadStatus(Uri base, FactoryResponse response) {
    if (response.statusCode == HttpStatus.unauthorized) {
      throw const SignInRequired();
    }
    if (response.statusCode == HttpStatus.forbidden) {
      throw ReadForbidden(response.detailCode);
    }
    if (response.statusCode == HttpStatus.tooManyRequests) {
      final next = _retryDeadline(response.retryAfter, now().toUtc());
      final current = _retryAt[base];
      final deadline = current != null && current.isAfter(next)
          ? current
          : next;
      _retryAt[base] = deadline;
      throw FactoryRateLimited(deadline);
    }
  }

  static _Json _decodeJson(FactoryResponse response) =>
      _expect<_Json>(_decodeBody(response));

  static Object? _decodeBody(FactoryResponse response) {
    if (response.statusCode != HttpStatus.ok ||
        response.body.length > _maxResponseBytes) {
      throw const FactoryReadException();
    }
    return jsonDecode(utf8.decode(response.body));
  }

  void close() {
    if (_closed) return;
    _closed = true;
    _transport.close();
    for (final watch in _watches) {
      watch.stop();
    }
    _endSupervisorWatches();
  }
}

final _seconds = RegExp(r'^[0-9]+$');
const _maxRetry = Duration(hours: 1);

DateTime _retryDeadline(String? header, DateTime now) {
  final value = header?.trim();
  if (value != null && _seconds.hasMatch(value)) {
    // Clamp before multiplying seconds into Duration's microseconds.
    final seconds = int.tryParse(value);
    return now.add(
      seconds == null || seconds >= _maxRetry.inSeconds
          ? _maxRetry
          : Duration(seconds: seconds),
    );
  }
  final date = value == null ? null : _httpDate(value, now);
  // A malformed or absent header must not turn a 429 into a retry loop.
  if (date == null) return now.add(const Duration(minutes: 1));
  if (!date.isAfter(now)) return now;
  final cap = now.add(_maxRetry);
  return date.isAfter(cap) ? cap : date;
}

// HTTP senders use IMF-fixdate; recipients can also receive these two
// obsolete wire forms. Normalize them before validating the calendar date.
final _rfc850 = RegExp(
  r'^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), '
  r'(\d\d)-([A-Za-z]{3})-(\d\d) (\d\d:\d\d:\d\d) GMT$',
);
final _asctime = RegExp(
  r'^([A-Za-z]{3}) ([A-Za-z]{3}) ([ \d]\d) (\d\d:\d\d:\d\d) (\d{4})$',
);

DateTime? _httpDate(String value, DateTime now) {
  var standard = value;
  final legacy = _rfc850.firstMatch(value);
  if (legacy != null) {
    final yy = int.parse(legacy[4]!);
    final year = now.year + 50 - ((now.year + 50 - yy) % 100);
    standard =
        '${value.substring(0, 3)}, ${legacy[2]} ${legacy[3]} '
        '$year ${legacy[5]} GMT';
  } else if (_asctime.firstMatch(value) case final match?) {
    final day = match[3]!.replaceFirst(' ', '0');
    standard = '${match[1]}, $day ${match[2]} ${match[5]} ${match[4]} GMT';
  }
  // HttpDate.parse (like DateTime.utc) carries out-of-range days forward.
  // Round-trip so e.g. 31 February cannot choose the client's retry time.
  if (standard.length != 29) return null;
  try {
    final date = HttpDate.parse(standard);
    return HttpDate.format(date) == standard ? date : null;
  } on HttpException {
    return null;
  }
}

final class _IoTransport implements FactoryTransport {
  final _active = <HttpClient>{};

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    // A request owns its socket pool. A timeout, oversized body, or close can
    // tear it down immediately without cancelling reads for another origin.
    final client = HttpClient()
      ..autoUncompress = false
      ..connectionTimeout = _readTimeout
      ..findProxy = (_) => 'DIRECT';
    _active.add(client);
    try {
      // Share a single deadline, but never let a body timeout discard headers
      // that have already arrived, even when the handshake used most of it.
      final elapsed = Stopwatch()..start();
      final response = await _send(client, uri, session, post).timeout(_readTimeout);
      final remaining = _readTimeout - elapsed.elapsed;
      final status = response.statusCode;
      // A Supervisor change can answer 201. A refused Supervisor read or
      // change names a reason.
      final supervisor = uri.path.startsWith(_supervisorPath);
      final change = post != null && supervisor;
      if (status == HttpStatus.ok || (change && status == HttpStatus.created)) {
        final body = await _body(response, _maxResponseBytes).timeout(remaining);
        return FactoryResponse(status, body, date: response.headers.date);
      }
      final limited = status == HttpStatus.tooManyRequests;
      final retry = limited ? response.headers[HttpHeaders.retryAfterHeader] : null;
      final retryAfter = retry?.length == 1 ? retry!.single : null;
      // Ordinary reads use only Retry-After. The anonymous device poll also
      // needs the controller's reason when that header is absent.
      final needsBody = status == HttpStatus.accepted ||
          status == HttpStatus.badRequest ||
          status == HttpStatus.forbidden ||
          (supervisor && status == HttpStatus.conflict) ||
          (change && status == HttpStatus.unprocessableEntity) ||
          (limited && post != null);
      if (needsBody && remaining > Duration.zero) {
        final budget = remaining < _controlBodyTimeout ? remaining : _controlBodyTimeout;
        try {
          final body = await _body(response, _maxRefusalBytes).timeout(budget);
          return FactoryResponse(status, body, retryAfter: retryAfter);
        } on TimeoutException {
          // The socket pool is closed below, including a stalled stream.
        } on IOException {
          // A truncated response cannot supply a reliable code or interval.
        } on FactoryReadException {
          // Encoded or oversized payloads are unusable, not lost headers.
        }
      }
      return FactoryResponse(status, const [], retryAfter: retryAfter);
    } finally {
      _active.remove(client);
      client.close(force: true);
    }
  }

  static Future<HttpClientResponse> _send(
    HttpClient client,
    Uri uri,
    String? session,
    Map<String, Object?>? post,
  ) async {
    // The profiler retains headers and bodies, including session material.
    if (HttpClient.enableTimelineLogging &&
        (session != null || post != null || uri.path.startsWith(FactoryClient._teamsPath))) {
      throw const FactoryReadException();
    }
    final request = await (post == null ? client.getUrl(uri) : client.postUrl(uri));
    request.followRedirects = false;
    request.headers.set(HttpHeaders.acceptHeader, 'application/json');
    // Keep the byte ceiling meaningful even for hostile compressed input.
    request.headers.set(HttpHeaders.acceptEncodingHeader, 'identity');
    if (session != null) {
      request.headers.set('X-Synth-City-User-Session', session);
    }
    if (post != null) {
      request.headers.contentType = ContentType.json;
      request.add(utf8.encode(jsonEncode(post)));
    }
    return request.close();
  }

  static Future<List<int>> _body(HttpClientResponse response, int limit) async {
    final encoding = response.headers[HttpHeaders.contentEncodingHeader];
    if ((encoding != null &&
            (encoding.length != 1 || encoding.single.toLowerCase() != 'identity')) ||
        response.contentLength > limit) {
      throw const FactoryReadException();
    }
    final bytes = BytesBuilder(copy: false);
    await for (final chunk in response) {
      // Chunked responses have no declared length.
      if (chunk.length > limit - bytes.length) {
        throw const FactoryReadException();
      }
      bytes.add(chunk);
    }
    return bytes.takeBytes();
  }

  @override
  void close() {
    // A closed request removes itself from the set, so go through a copy.
    for (final client in _active.toList()) {
      client.close(force: true);
    }
  }
}
