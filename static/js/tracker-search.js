// tracker-search.js — выбор участников и поиск

async function selectRunner(runnerId) {
    const runnerId_str = String(runnerId);

    if (selectedRunnerIds.size >= CONFIG.MAX_SELECTED) {
        alert(`Максимум можно выбрать ${CONFIG.MAX_SELECTED} участников`);
        return;
    }
    if (selectedRunnerIds.has(runnerId_str)) {
        alert('Этот участник уже отслеживается');
        return;
    }

    const runner = allRunners.find(r => String(r.id) === runnerId_str);
    if (!runner) {
        alert('Участник не найден в базе');
        return;
    }

    selectedRunnerIds.add(runnerId_str);
    saveSelectedToStorage();

    if (runnerMarkers[runnerId_str]) {
        if (!map.hasLayer(runnerMarkers[runnerId_str])) {
            runnerMarkers[runnerId_str].addTo(map);
        }
    } else {
        createRunnerMarker(runner);
    }

    updateSelectedList();
    updateStatus(`Отслеживание: ${runner.full_name} (${selectedRunnerIds.size}/${CONFIG.MAX_SELECTED})`);

    const resultsDiv = document.getElementById('searchResults');
    if (resultsDiv && resultsDiv.style.display !== 'none') {
        searchRunners();
    }
}

async function deselectRunner(runnerId) {
    const runnerId_str = String(runnerId);
    const wasActive = activeRunnerId === runnerId_str;
    selectedRunnerIds.delete(runnerId_str);
    saveSelectedToStorage();

    if (runnerMarkers[runnerId_str]) {
        if (map.hasLayer(runnerMarkers[runnerId_str])) {
            map.removeLayer(runnerMarkers[runnerId_str]);
        }
        activePopups.delete(runnerId_str);
    }

    if (wasActive) hideRunnerPanel();
    else updateSelectedList();
    updateStatus(`Отслеживание остановлено (${selectedRunnerIds.size}/${CONFIG.MAX_SELECTED})`);
}

async function clearSelection() {
    if (!confirm('Удалить всех отслеживаемых участников?')) return;

    for (const runnerId of Array.from(selectedRunnerIds)) {
        await deselectRunner(runnerId);
    }
    clearSelectedStorage();
}

function updateSelectedList() {
    const selectedListDiv = document.getElementById('selectedList');
    if (!selectedListDiv) return;

    const countEl = document.getElementById('selectedCount');
    if (countEl) countEl.textContent = selectedRunnerIds.size;

    if (selectedRunnerIds.size === 0) {
        selectedListDiv.innerHTML = '<div class="empty-selection">Нет отслеживаемых участников</div>';
        return;
    }

    let html = '<div class="selected-runner-list">';

    selectedRunnerIds.forEach(runnerId => {
        const runner = allRunners.find(r => String(r.id) === String(runnerId));
        if (!runner) return;
        const isActive = activeRunnerId === String(runnerId);
        html += `
            <div class="selected-runner-item${isActive ? ' selected-runner-item--active' : ''}" onclick="showRunnerPanelById('${runnerId}')">
                <div class="selected-runner-info">
                    <strong class="selected-runner-number">№${runner.start_number}</strong>
                    <div class="selected-runner-name">${runner.full_name}</div>
                    <div class="selected-runner-category">${runner.category || ''}</div>
                </div>
                <button class="selected-runner-remove" onclick="event.stopPropagation(); deselectRunner('${runnerId}')">✕</button>
            </div>
        `;
    });

    html += '</div>';
    html += `<button class="selected-runner-clear" onclick="clearSelection()">Очистить всех</button>`;

    selectedListDiv.innerHTML = html;
}

function searchRunners() {
    const query = document.getElementById('searchInput');
    if (!query) return;

    const searchText = KMUtils.searchNorm(query.value);
    const resultsDiv = document.getElementById('searchResults');

    if (!searchText) {
        resultsDiv.innerHTML = '';
        resultsDiv.style.display = 'none';
        return;
    }

    // Поиск по номеру — сортируем по возрастанию номера, поиск по фамилии — по алфавиту.
    // Текстовый запрос матчится только по фамилии с начала строки (как на странице
    // результатов) — иначе "по" находит "Полину" через middle-of-word совпадение с именем.
    const isNumericQuery = /^\d+$/.test(searchText);

    const results = allRunners.filter(runner => isNumericQuery
        ? String(runner.start_number).includes(searchText)
        : KMUtils.searchNorm(runner.surname).startsWith(searchText)
    ).sort((a, b) => isNumericQuery
        ? a.start_number - b.start_number
        : a.full_name.localeCompare(b.full_name, 'ru')
    ).slice(0, 15);

    if (results.length === 0) {
        resultsDiv.innerHTML = '<div style="padding: 10px; color: #999;">Участники не найдены</div>';
        resultsDiv.style.display = 'block';
        return;
    }

    let html = '<div style="max-height: 400px; overflow-y: auto;">';

    results.forEach(runner => {
        const isSelected  = selectedRunnerIds.has(String(runner.id));
        const canSelect   = !isSelected && selectedRunnerIds.size < CONFIG.MAX_SELECTED;
        const statusColor = getStatusColor(runner.status);

        html += `
            <div style="padding: 10px; border-bottom: 1px solid #eee; display: flex; justify-content: space-between; align-items: center;">
                <div style="flex: 1;">
                    <strong>№${runner.start_number}</strong> ${runner.full_name}
                    <div style="font-size: 11px; color: #666;">${runner.category || ''}</div>
                    <div style="font-size: 11px; color: ${statusColor}; margin-top: 3px;">● ${getStatusText(runner.status)}</div>
                </div>
                <button
                    onclick="selectRunner('${runner.id}')"
                    style="padding: 6px 12px;
                           background: ${isSelected ? '#90EE90' : canSelect ? '#EE2D62' : '#ccc'};
                           color: white;
                           border: none;
                           border-radius: 3px;
                           cursor: ${canSelect ? 'pointer' : 'not-allowed'};
                           font-weight: bold;"
                    ${!canSelect && !isSelected ? 'disabled' : ''}
                >
                    ${isSelected ? '✓' : '+'}
                </button>
            </div>
        `;
    });

    html += '</div>';
    resultsDiv.innerHTML = html;
    resultsDiv.style.display = 'block';
}

function setupSearch() {
    const searchInput = document.getElementById('searchInput');
    if (!searchInput) return;

    let searchTimeout;
    searchInput.addEventListener('input', () => {
        clearTimeout(searchTimeout);
        searchTimeout = setTimeout(searchRunners, 300);
    });

    document.addEventListener('click', (event) => {
        const resultsDiv = document.getElementById('searchResults');
        if (resultsDiv && !searchInput.contains(event.target) && !resultsDiv.contains(event.target)) {
            resultsDiv.style.display = 'none';
        }
    });
}
