// Base JavaScript functionality for the application

document.addEventListener('DOMContentLoaded', function () {
    // Match chart-legend tip popovers (Bootstrap, not native title tooltips)
    if (window.bootstrap?.Tooltip) {
        document.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(function (el) {
            window.bootstrap.Tooltip.getOrCreateInstance(el, {
                container: 'body',
                trigger: 'hover focus',
                placement: 'top',
            });
        });
    }

    function copyToClipboard(text) {
        try {
            const p = navigator.clipboard && navigator.clipboard.writeText(text);
            if (p && typeof p.catch === 'function') {
                void p.catch(function () {
                    void 0;
                });
            }
        } catch (ignored) {
            void ignored;
        }
    }

    document.addEventListener('click', function (e) {
        const agentUrlBtn = e.target.closest('[data-copy-agent-url]');
        if (agentUrlBtn) {
            if (agentUrlBtn.disabled) {
                return;
            }
            const url = agentUrlBtn.getAttribute('data-copy-agent-url');
            if (!url) {
                return;
            }
            e.preventDefault();
            const idle = agentUrlBtn.querySelector('.js-copy-url-idle');
            const done = agentUrlBtn.querySelector('.js-copy-url-done');
            idle?.classList.add('d-none');
            done?.classList.remove('d-none');
            setTimeout(function () {
                idle?.classList.remove('d-none');
                done?.classList.add('d-none');
            }, 1000);
            copyToClipboard(url);
            return;
        }

        const promptBtn = e.target.closest('[data-copy-prompt]');
        if (promptBtn) {
            if (promptBtn.disabled) {
                return;
            }
            const ta = document.getElementById(
                promptBtn.getAttribute('data-copy-prompt')
            );
            if (!ta || !ta.value) {
                return;
            }
            e.preventDefault();
            const idle = promptBtn.querySelector('.js-copy-prompt-idle');
            const done = promptBtn.querySelector('.js-copy-prompt-done');
            idle?.classList.add('d-none');
            done?.classList.remove('d-none');
            setTimeout(function () {
                idle?.classList.remove('d-none');
                done?.classList.add('d-none');
            }, 1000);
            copyToClipboard(ta.value);
            return;
        }

        const lineBtn = e.target.closest('.copy-btn[data-clipboard-text]');
        if (!lineBtn) {
            return;
        }
        e.preventDefault();
        const text = lineBtn.getAttribute('data-clipboard-text');
        const icon = lineBtn.querySelector('i');
        const prev = icon && icon.getAttribute('class');
        if (icon && prev) {
            icon.setAttribute('class', 'fa-solid fa-check');
            setTimeout(function () {
                icon.setAttribute('class', prev);
            }, 1000);
        }
        copyToClipboard(text);
    });

    document.querySelectorAll('[id^="details-"]').forEach(function (modal) {
        const copyAiBtn = modal.querySelector('[data-copy-prompt]');

        modal.addEventListener('show.bs.modal', function (event) {
            const modalBody = this.querySelector('.modal-body');
            if (modalBody.dataset.loaded === 'true') {
                return;
            }

            const opener = event.relatedTarget;
            const resultId = opener && opener.getAttribute('data-result-id');
            if (!resultId) {
                return;
            }

            fetch('/projects/_result-details/' + resultId)
                .then(function (r) {
                    return r.text();
                })
                .then(function (html) {
                    modalBody.innerHTML = html;
                    modalBody.dataset.loaded = 'true';
                    if (copyAiBtn) {
                        copyAiBtn.disabled = false;
                    }
                });
        });
    });

    document.querySelectorAll('.suite-tabs').forEach(function (tabs) {
        function updateFades() {
            const hiddenWidth = tabs.scrollWidth - tabs.clientWidth;
            tabs.classList.toggle('suite-tabs-fade-start', tabs.scrollLeft > 1);
            tabs.classList.toggle(
                'suite-tabs-fade-end',
                tabs.scrollLeft < hiddenWidth - 1
            );
        }

        const active = tabs.querySelector('.nav-link.active');
        if (active) {
            const tabsRect = tabs.getBoundingClientRect();
            const activeRect = active.getBoundingClientRect();
            tabs.scrollLeft +=
                activeRect.left -
                tabsRect.left -
                (tabsRect.width - activeRect.width) / 2;
        }

        updateFades();
        tabs.addEventListener('scroll', updateFades);
        window.addEventListener('resize', updateFades);
    });

    function syncExpandParam(open) {
        const url = new URL(window.location.href);
        if (open) {
            url.searchParams.set('expand', 'true');
        } else {
            url.searchParams.delete('expand');
        }
        window.history.replaceState(null, '', url);
    }

    function applyExpandToUrl(url, open) {
        if (open) {
            url.searchParams.set('expand', 'true');
        } else {
            url.searchParams.delete('expand');
        }
        return url;
    }

    document
        .querySelectorAll(
            'details.troubleshooting, details.suite-troubleshooting'
        )
        .forEach(function (panel) {
            panel.addEventListener('toggle', function () {
                syncExpandParam(panel.open);
            });
        });

    // Suite tab hrefs are rendered from the initial request; stamp the live
    // panel state on click so expand carries to the next suite.
    document.querySelectorAll('.suite-tabs a.nav-link').forEach(function (link) {
        link.addEventListener('click', function (event) {
            const panel = document.querySelector(
                'details.suite-troubleshooting, details.troubleshooting'
            );
            if (!panel) {
                return;
            }
            event.preventDefault();
            const url = applyExpandToUrl(
                new URL(link.href, window.location.origin),
                panel.open
            );
            window.location.assign(url.pathname + url.search + url.hash);
        });
    });
});
