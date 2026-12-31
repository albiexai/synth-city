part of 'main.dart';

class _Shell extends StatefulWidget {
  const _Shell({
    super.key,
    required this.controller,
    required this.client,
    required this.changeController,
    required this.checkSignIn,
    required this.backToFactories,
  });

  final OverviewController controller;
  final FactoryClient client;
  final VoidCallback changeController;
  final bool backToFactories;
  final VoidCallback checkSignIn;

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
  bool workAllTime = false;
  int? workCampaign;
  late final origin = widget.controller.origin;
  bool get denied => widget.controller.status == OverviewStatus.signInRequired;

  @override
  void initState() {
    super.initState();
    // Read once per selection. The dashboard can load independently.
    if (!denied) unawaited(widget.controller.readVersion());
  }

  void select(int next) {
    if (next == tab || denied) return;
    setState(() {
      visited.add(next);
      tab = next;
    });
  }

  void overview() => select(0);

  void openWork(String category, {int? campaignId}) {
    if (denied) return;
    // A tile requests a new result set, independent of the last team's
    // filter or detail. Ordinary bottom-bar switches preserve the stack.
    setState(() {
      workCategory = category;
      workCampaign = campaignId;
      workAllTime = campaignId == null;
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

  void changeController() => widget.changeController();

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
            controllerVersion: controller.version.label,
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
          enabled: !denied && controller.refusal == null,
          now: controller.now,
          retryIn: controller.retryIn,
          onRefresh: () => controller.refresh(
            visible: () => context.mounted && VisibleRefresh.isVisible(context),
          ),
          interrupted: () => controller.interrupted,
          onAsked: controller.readHostAgain,
          child: Scaffold(
            appBar: AppBar(
              toolbarHeight:
                  kToolbarHeight *
                  MediaQuery.textScalerOf(context).scale(16) /
                  16,
              title: Row(
                children: [
                  const SquareMark(),
                  const SizedBox(width: 8),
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
                  promoteRefresh: true,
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
                openCampaign: (id) => openWork('all', campaignId: id),
                openItem: (id) => openWorkItem(
                  context,
                  client: widget.client,
                  origin: origin,
                  id: id,
                  onSignInRequired: controller.onSignInRequired,
                ),
                changeController: changeController,
                checkSignIn: widget.checkSignIn,
              ),
            ),
          ),
        ),
      ),
      1 => WorkListScreen(
        client: widget.client,
        origin: origin,
        category: workCategory,
        startAllTime: workAllTime,
        campaignId: workCampaign,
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
    final navigator = Navigator(
      key: navigators[index],
      onGenerateRoute: (_) => mobileRoute<void>(context, (_) => root(index)),
    );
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
            // Overview is normally the system Back exit; a reminder can now
            // have an item detail above it, without mounting the Work list.
            child: index == 0
                ? NavigatorPopHandler<void>(
                    enabled: active,
                    onPopWithResult: (_) {
                      if (active) navigators[0].currentState?.maybePop();
                    },
                    child: navigator,
                  )
                : navigator,
          ),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final shellRoute = ModalRoute.of(context)!;
    return PopScope<Object?>(
      canPop: tab == 0 && !widget.backToFactories,
      onPopInvokedWithResult: (popped, _) {
        if (popped) return;
        if (tab != 0) {
          back();
        } else if (widget.backToFactories &&
            !(navigators[0].currentState?.canPop() ?? false)) {
          changeController();
        }
      },
      child: ShellActions(
        changeController: changeController,
        about: about,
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
            Divider(
              height: 1,
              thickness: 1,
              color: Theme.of(context).colorScheme.outlineVariant,
            ),
            NavigationBar(
              selectedIndex: tab,
              onDestinationSelected: select,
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
          ],
        ),
      ),
    );
  }
}
