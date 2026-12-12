/**
 * Log Panel Manager - Real-time server log streaming
 */

class LogPanelManager {
    constructor(socket) {
        this.socket = socket;
        this.isSubscribed = false;
        this.subscriptionPending = false;
        this.subscribedSources = new Set();
        this.cursors = {};
        this.discardPendingHistory = false;
        this.autoScroll = true;
        this.maxEntries = 500;  // Keep last 500 entries
        this.enabledSources = new Set(['llm', 'tool', 'workflow']);  // Default: LLM, Tools, and Workflows
        
        // DOM elements
        this.panel = document.getElementById('logPanel');
        this.header = document.getElementById('logPanelHeader');
        this.toggle = document.getElementById('logPanelToggle');
        this.content = document.getElementById('logPanelContent');
        this.entries = document.getElementById('logEntries');
        this.sourceToggles = document.getElementById('logSourceToggles');
        this.clearBtn = document.getElementById('logClearBtn');
        this.scrollBtn = document.getElementById('logScrollBtn');
        this.resizeHandle = document.getElementById('logPanelResize');
        
        // Default height
        this.panelHeight = 200;
        this.isCollapsed = true;
        
        this._init();
    }
    
    _init() {
        // Toggle collapse
        this.header.addEventListener('click', (e) => {
            // Don't toggle if clicking controls
            if (e.target.closest('.log-panel-controls')) return;
            this._toggleCollapse();
        });
        
        // Source toggles
        this.sourceToggles.querySelectorAll('.log-source-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const source = btn.dataset.source;
                btn.classList.toggle('active');
                
                if (btn.classList.contains('active')) {
                    this.enabledSources.add(source);
                } else {
                    this.enabledSources.delete(source);
                }
                
                this._saveState();
                this._syncSubscription();
            });
        });
        
        // Clear button
        this.clearBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            this._clearEntries();
        });
        
        // Auto-scroll toggle
        this.scrollBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            this.autoScroll = !this.autoScroll;
            this.scrollBtn.dataset.enabled = this.autoScroll;
            this._saveState();
        });
        
        // Resize handle
        this._setupResize();
        
        // Socket events
        this._setupSocketEvents();
        
        // Restore settings while starting each page with the panel collapsed.
        this._loadState();
        this._applyCollapseState();
    }
    
    _toggleCollapse() {
        this.isCollapsed = !this.isCollapsed;
        this._applyCollapseState();
        this._saveState();
    }

    _applyCollapseState() {
        if (this.isCollapsed) {
            this.panel.classList.add('collapsed');
            this.panel.style.height = '40px';
            document.body.classList.remove('log-panel-open');
        } else {
            this.panel.classList.remove('collapsed');
            this.panel.style.height = `${this.panelHeight}px`;
            document.body.classList.add('log-panel-open');
            document.body.style.setProperty('--log-panel-height', `${this.panelHeight}px`);
        }
        this._syncSubscription();
    }
    
    _setupResize() {
        let startY, startHeight;
        
        const onMouseMove = (e) => {
            const deltaY = startY - e.clientY;
            const newHeight = Math.min(Math.max(startHeight + deltaY, 100), 600);
            this.panelHeight = newHeight;
            this.panel.style.height = `${newHeight}px`;
            document.body.style.setProperty('--log-panel-height', `${newHeight}px`);
        };
        
        const onMouseUp = () => {
            document.removeEventListener('mousemove', onMouseMove);
            document.removeEventListener('mouseup', onMouseUp);
            this._saveState();
        };
        
        this.resizeHandle.addEventListener('mousedown', (e) => {
            e.preventDefault();
            startY = e.clientY;
            startHeight = this.panel.offsetHeight;
            document.addEventListener('mousemove', onMouseMove);
            document.addEventListener('mouseup', onMouseUp);
        });
    }
    
    _setupSocketEvents() {
        this.socket.on('connect', () => this._syncSubscription());
        this.socket.on('disconnect', () => {
            this.isSubscribed = false;
            this.subscriptionPending = false;
        });

        this.socket.on('logs:subscribed', (data) => {
            this.subscriptionPending = false;
            this.isSubscribed = true;
            this.subscribedSources = new Set(data.sources);
            for (const [source, cursor] of Object.entries(data.cursors || {})) {
                if (this.discardPendingHistory || (!this.isCollapsed && this.enabledSources.has(source))) {
                    this.cursors[source] = cursor;
                }
            }
            if (!this.isCollapsed && !this.discardPendingHistory) {
                for (const entry of data.history || []) {
                    if (this.enabledSources.has(entry.source)) this._addEntry(entry, true);
                }
                this._scrollToBottom();
            }
            this.discardPendingHistory = false;
            this._syncSubscription();
        });

        this.socket.on('logs:unsubscribed', () => {
            this.subscriptionPending = false;
            this.isSubscribed = false;
            this._syncSubscription();
        });

        this.socket.on('logs:entry', (entry) => {
            if (this.isCollapsed || !this.enabledSources.has(entry.source)) return;
            if (entry.cursor) this.cursors[entry.source] = entry.cursor;
            this._addEntry(entry, false);
        });
    }

    _syncSubscription() {
        // Serialize changes so a fast close or filter change can't overtake a replay.
        if (this.subscriptionPending || !this.socket.connected) return;
        if (this.isCollapsed) {
            if (!this.isSubscribed) return;
            this.subscriptionPending = true;
            this.socket.emit('logs:unsubscribe');
            return;
        }

        const sources = Array.from(this.enabledSources);
        if (this.isSubscribed && sources.length === this.subscribedSources.size &&
            sources.every(source => this.subscribedSources.has(source))) return;
        this.subscriptionPending = true;
        this.socket.emit(this.isSubscribed ? 'logs:set_sources' : 'logs:subscribe', {
            sources,
            after: { ...this.cursors }
        });
    }

    _addEntry(entry, historical) {
        const div = document.createElement('div');
        div.className = `log-entry log-entry-${entry.level}`;
        
        // Make expandable if has details
        if (entry.details && Object.keys(entry.details).length > 0) {
            div.classList.add('expandable');
            div.addEventListener('click', () => {
                div.classList.toggle('expanded');
            });
        }
        
        // Format timestamp
        const time = new Date(entry.timestamp);
        const timeStr = time.toLocaleTimeString('en-US', {
            hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit'
        });
        const day = time.toDateString() === new Date().toDateString() ? '' :
            time.toLocaleDateString('en-US', {month: 'short', day: 'numeric'}) + ' ';
        
        div.innerHTML = `
            <span class="log-time">${day}${timeStr}</span>
            <span class="log-source log-source-${entry.source}">${entry.source.toUpperCase()}</span>
            <span class="log-message">${this._escapeHtml(entry.title)}</span>
            ${this._formatDetails(entry.details)}
        `;
        
        if (!historical) {
            div.classList.add('new');
            setTimeout(() => div.classList.remove('new'), 1000);
        }
        
        // A newly enabled source can add older records to an existing timeline.
        div.dataset.timestamp = entry.timestamp;
        let next = null;
        if (historical) {
            let previous = this.entries.lastElementChild;
            while (previous && previous.dataset.timestamp > entry.timestamp) {
                next = previous;
                previous = previous.previousElementSibling;
            }
        }
        this.entries.insertBefore(div, next);
        
        // Trim old entries
        while (this.entries.children.length > this.maxEntries) {
            this.entries.removeChild(this.entries.firstChild);
        }
        
        if (!historical) this._scrollToBottom();
    }

    _scrollToBottom() {
        if (this.autoScroll) {
            this.entries.scrollTop = this.entries.scrollHeight;
        }
    }
    
    _addSystemEntry(message) {
        const div = document.createElement('div');
        div.className = 'log-entry log-entry-info';
        
        const time = new Date();
        const timeStr = time.toLocaleTimeString('en-US', { 
            hour12: false, 
            hour: '2-digit', 
            minute: '2-digit', 
            second: '2-digit' 
        });
        
        div.innerHTML = `
            <span class="log-time">${timeStr}</span>
            <span class="log-source log-source-sys">SYS</span>
            <span class="log-message">${this._escapeHtml(message)}</span>
        `;
        
        this.entries.appendChild(div);
        this._scrollToBottom();
    }
    
    _formatDetails(details) {
        if (!details || Object.keys(details).length === 0) return '';
        
        const items = Object.entries(details)
            .filter(([k, v]) => v !== null && v !== undefined && v !== '')
            .map(([k, v]) => {
                let displayValue = v;
                if (typeof v === 'object') {
                    displayValue = JSON.stringify(v);
                } else if (typeof v === 'number' && k.includes('cost')) {
                    displayValue = `$${v.toFixed(4)}`;
                } else if (typeof v === 'number' && k.includes('duration')) {
                    displayValue = `${v.toFixed(0)}ms`;
                }
                // Format key nicely
                const formattedKey = k.replace(/_/g, ' ');
                return `<div><strong>${formattedKey}:</strong> ${this._escapeHtml(String(displayValue))}</div>`;
            })
            .join('');
        
        return `<div class="log-details">${items}</div>`;
    }
    
    _clearEntries() {
        // Keep the cursors so reopening the panel does not restore cleared rows.
        this.discardPendingHistory = this.subscriptionPending && !this.isCollapsed;
        this.entries.innerHTML = '';
        this._addSystemEntry('Logs cleared');
    }
    
    _escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text;
        return div.innerHTML;
    }
    
    _saveState() {
        localStorage.setItem('jarvis_log_panel', JSON.stringify({
            height: this.panelHeight,
            autoScroll: this.autoScroll,
            enabledSources: Array.from(this.enabledSources)
        }));
    }
    
    _loadState() {
        try {
            const saved = localStorage.getItem('jarvis_log_panel');
            if (saved) {
                const state = JSON.parse(saved);
                this.panelHeight = state.height || 200;
                this.autoScroll = state.autoScroll !== false;
                
                if (Array.isArray(state.enabledSources)) {
                    this.enabledSources.clear();
                    this.sourceToggles.querySelectorAll('.log-source-btn').forEach(btn => {
                        const source = btn.dataset.source;
                        const enabled = state.enabledSources.includes(source);
                        if (enabled) this.enabledSources.add(source);
                        btn.classList.toggle('active', enabled);
                    });
                }
                
                this.scrollBtn.dataset.enabled = this.autoScroll;
            }
        } catch (e) {
            console.warn('[LOGS] Failed to load saved state:', e);
        }
    }
    
    // Public method to programmatically open/close
    toggle() {
        this._toggleCollapse();
    }
    
    open() {
        if (this.isCollapsed) {
            this._toggleCollapse();
        }
    }
    
    close() {
        if (!this.isCollapsed) {
            this._toggleCollapse();
        }
    }
}

// Export for use in app.js
window.LogPanelManager = LogPanelManager;
