part of 'main.dart';

class _Shell extends StatefulWidget {
  const _Shell({super.key, required this.controller, required this.client});

  final OverviewController controller;
  final FactoryClient client;

  @override
  State<_Shell> createState() => _ShellState();
}

class _ShellState extends State<_Shell> {
  static const destinations = [
    ('Overview', Icons.dashboard_outlined, Icons.dashboard),
    ('Work', Icons.work_outline, Icons.work),
    ('Teams', Icons.groups_outlined, Icons.groups),
    ('Campaigns', Icons.flag_outlined, Icons.flag),
  ];

  final navigators = List.generate(4, (_) => GlobalKey<NavigatorState>());
  final visited = {0};
  int tab = 0;
  String workCategory = 'all';
  late final origin = widget.controller.origin;
  bool get denied => widget.controller.status == OverviewStatus.signInRequired;

  void select(int next) {
    if (next == tab || denied) return;
    setState(() {
      visited.add(next);
      tab = next;
    });
  }

  void overview() => select(0);

  void openWork(String category) {
    if (denied) return;
    // A tile requests a new result set, independent of the last team's
    // filter or detail. Ordinary bottom-bar switches preserve the stack.
    setState(() {
      workCategory = category;
      navigators[1] = GlobalKey<NavigatorState>();
      visited.add(1);
      tab = 1;
    });
  }

  Future<void> back() async {
    final owner = tab;
    final navigator = navigators[owner].currentState;
    if (navigator != null && await navigator.maybePop()) return;
    if (mounted && owner == tab) overview();
  }

  Future<void> changeController() async {
    final next = await showDialog<Uri>(
      context: context,
      animationStyle: MediaQuery.disableAnimationsOf(context)
          ? AnimationStyle.noAnimation
          : null,
      builder: (_) => _OriginDialog(current: origin),
    );
    if (mounted && next != null) widget.controller.selectOrigin(next);
  }

  void about() {
    final controller = widget.controller;
    Navigator.of(context).push<void>(
      mobileRoute(
        context,
        (_) => ListenableBuilder(
          listenable: controller,
          builder: (_, _) => AboutScreen(
            origin: controller.origin,
            factoryName: controller.factoryName,
          ),
        ),
      ),
    );
  }

  Widget root(int index) {
    final controller = widget.controller;
    return switch (index) {
      0 => ListenableBuilder(
        listenable: controller,
        builder: (context, _) => VisibleRefresh(
          scope: controller.refreshScope,
          enabled: !denied,
          now: controller.now,
          retryIn: controller.retryIn,
          onRefresh: () => controller.refresh(
            visible: () => context.mounted && VisibleRefresh.isVisible(context),
          ),
          interrupted: () => controller.interrupted,
          child: Scaffold(
            appBar: AppBar(
              toolbarHeight:
                  kToolbarHeight *
                  MediaQuery.textScalerOf(context).scale(16) /
                  16,
              title: Row(
                children: [
                  const CompactLogo(width: 112),
                  const SizedBox(width: 12),
                  Expanded(
                    child: FactoryIdentity(
                      origin: origin,
                      name: controller.factoryName,
                      inToolbar: true,
                    ),
                  ),
                ],
              ),
              actions: [
                ReadOverflow(
                  refreshKey: 'overview-refresh',
                  canRefresh:
                      VisibleRefresh.isCurrentOf(context) &&
                      controller.canRefresh &&
                      controller.retryIn() <= Duration.zero,
                ),
              ],
            ),
            body: SafeArea(
              child: OverviewDashboard(
                controller: controller,
                openWork: openWork,
                changeController: changeController,
              ),
            ),
          ),
        ),
      ),
      1 => WorkListScreen(
        client: widget.client,
        origin: origin,
        category: workCategory,
        onSignInRequired: controller.onSignInRequired,
      ),
      2 => TeamsScreen(
        client: widget.client,
        origin: origin,
        onSignInRequired: controller.onSignInRequired,
      ),
      _ => CampaignsScreen(
        client: widget.client,
        origin: origin,
        onSignInRequired: controller.onSignInRequired,
      ),
    };
  }

  Widget branch(int index, ModalRoute<dynamic> shellRoute) {
    if (!visited.contains(index)) return const SizedBox.shrink();
    final active = index == tab && shellRoute.isCurrent;
    return ReadBranch(
      active: active,
      isCurrent: () =>
          mounted &&
          index == tab &&
          shellRoute.isCurrent &&
          origin == widget.controller.origin &&
          !denied,
      child: TickerMode(
        enabled: active,
        child: ExcludeFocus(
          excluding: !active,
          child: HeroControllerScope.none(
            child: Navigator(
              key: navigators[index],
              onGenerateRoute: (_) =>
                  mobileRoute<void>(context, (_) => root(index)),
            ),
          ),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final shellRoute = ModalRoute.of(context)!;
    final roles = BlueHourRoles.of(context);
    final muted = Theme.of(context).colorScheme.onSurfaceVariant;
    return PopScope<Object?>(
      canPop: tab == 0,
      onPopInvokedWithResult: (popped, _) {
        if (!popped && tab != 0) back();
      },
      child: ShellActions(
        changeController: changeController,
        about: about,
        overview: overview,
        child: Column(
          children: [
            Expanded(
              child: MediaQuery.removePadding(
                context: context,
                removeBottom: true, // NavigationBar owns the system inset.
                child: IndexedStack(
                  index: tab,
                  children: [
                    for (var i = 0; i < destinations.length; i++)
                      branch(i, shellRoute),
                  ],
                ),
              ),
            ),
            NavigationBarTheme(
              data: NavigationBarThemeData(
                iconTheme: WidgetStateProperty.resolveWith(
                  (states) => IconThemeData(
                    color: states.contains(WidgetState.selected)
                        ? roles.onAccent
                        : muted,
                  ),
                ),
              ),
              child: NavigationBar(
                selectedIndex: tab,
                onDestinationSelected: select,
                indicatorColor: roles.accent,
                animationDuration: MediaQuery.disableAnimationsOf(context)
                    ? Duration.zero
                    : const Duration(milliseconds: 180),
                labelBehavior: NavigationDestinationLabelBehavior.alwaysShow,
                destinations: [
                  for (final (label, icon, selected) in destinations)
                    NavigationDestination(
                      key: ValueKey('nav-${label.toLowerCase()}'),
                      label: label,
                      enabled: !denied || label == 'Overview',
                      icon: Icon(icon),
                      selectedIcon: Icon(selected),
                    ),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }
}
