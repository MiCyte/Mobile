import UIKit
import Capacitor

/// The app's one screen: Capacitor's web view on https://micyte.com/dashboard/, plus what a
/// phone expects of it that a browser tab does not do by itself: pull down to reload, swipe
/// from the edge to go back, a screen that does not zoom, and more than one account.
class MainViewController: CAPBridgeViewController {
    private let refresh = UIRefreshControl()

    override func capacitorDidLoad() {
        super.capacitorDidLoad()
        // The accounts on this phone (`AccountsPlugin`), registered before the first page
        // loads so the page can ask for them by name.
        bridge?.registerPluginInstance(AccountsPlugin())
        guard let webView = webView else { return }
        webView.allowsBackForwardNavigationGestures = true
        // The screen does not zoom (the operator, 2026-11-30): a pinch belongs to the surface
        // under it, a map or the domain graph, which zooms within itself. The dashboard's page
        // also fixes its scale for the app; this covers the sign-in pages, which do not.
        webView.scrollView.pinchGestureRecognizer?.isEnabled = false
        // Capacitor turns the bounce off, and a refresh control cannot be pulled without it.
        webView.scrollView.bounces = true
        refresh.addTarget(self, action: #selector(reload), for: .valueChanged)
        webView.scrollView.refreshControl = refresh
    }

    @objc private func reload() {
        webView?.reload()
        refresh.endRefreshing()
    }
}
