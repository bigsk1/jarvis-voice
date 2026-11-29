"""Keep direct and workflow tool references distinct in saved chat context."""

import json

import pytest
from test_mixed_source_followup import _history_assembler, followup
from test_web_chat_tool_completion_events import ChatHandler, conversation_store


def _workflow_with_canvas_page():
    return {
        'action': 'run', 'workflow_id': 'report',
        'results': [
            {'step': 3, 'tool': 'canvas', 'action': 'create', 'ok': True,
             'data': {'page_id': 'workflow-page', 'title': 'Created report',
                      'url': 'https://canvas.example.test/workflow-page'}},
        ],
    }


def _trace(tool, action, **arguments):
    return {'tool': tool, 'ok': True, 'arguments': {'action': action, **arguments}}


def _saved_prompt_sections(tmp_path, monkeypatch, calls):
    store = conversation_store.ConversationStore(tmp_path / 'conversations')
    conversation_id = store.create_conversation('Workflow references')['id']
    monkeypatch.setattr(conversation_store, 'get_conversation_store', lambda: store)
    handler = ChatHandler.__new__(ChatHandler)
    monkeypatch.setattr(handler, '_prepare_web_response_text', lambda *_: ('Done.', ''))
    monkeypatch.setattr(handler, '_compute_effective_evidence', lambda *_: None)

    data = {name: payload for name, payload, _ in calls}
    handler._save_message_response(
        {'ok': True, 'tool_trace': [trace for _, _, trace in calls]},
        data=data, pending_jobs=[], is_workflow='workflow' in data,
        workflow_data=data.get('workflow'), conversation_id=conversation_id, message_id='answer', mode='cloud',
        tools_used=[name for name, _, _ in calls], vision_result=None, stash_info=None,
        run_status='completed', was_cancelled=False, effective_provider=None, effective_model=None,
        human_reaction_eligible=False, response_usage=None, original_user_message='Review the results.',
    )

    reloaded = conversation_store.ConversationStore(tmp_path / 'conversations')
    monkeypatch.setattr(conversation_store, 'get_conversation_store', lambda: reloaded)
    history = handler._get_conversation_context(conversation_id)
    prompt = _history_assembler().format_conversation_context('What were the results?', history)
    return {
        tool: json.loads(payload)
        for line in prompt.splitlines() if line.startswith('  └─ ')
        for tool, payload in [line.removeprefix('  └─ ').split(' data: ', 1)]
    }


def test_saved_scheduling_followup_passes_only_delivery_selection_and_receipt_to_orchestrator(tmp_path, monkeypatch):
    calls = [
        ('create_reminder', {'reminder_id': 11, 'voice_delivery': 'kitchen_echo'}, {
            'tool': 'create_reminder', 'ok': True, 'arguments': {
                'title': 'Take the bins out', 'delivery': {'mode': 'speaker', 'speaker': 'Kitchen', 'key': 'PRIVATE_SENTINEL'},
            },
        }),
        ('schedule_task', {
            'task_id': 17, 'voice_delivery': 'silent', 'task': {'metadata': '{"private":"PRIVATE_SENTINEL"}'},
        }, _trace('schedule_task', 'create', delivery={'mode': 'silent'}, metadata={'private': 'PRIVATE_SENTINEL'})),
    ]
    sections = _saved_prompt_sections(tmp_path, monkeypatch, calls)

    assert sections['create_reminder']['voice_delivery'] == 'kitchen_echo'
    assert sections['create_reminder']['request']['delivery'] == {'mode': 'speaker', 'speaker': 'Kitchen'}
    assert sections['schedule_task']['voice_delivery'] == 'silent'
    assert sections['schedule_task']['request']['delivery'] == {'mode': 'silent'}
    assert 'PRIVATE_SENTINEL' not in json.dumps(sections)


@pytest.mark.parametrize('workflow_first', [True, False])
@pytest.mark.parametrize('direct_action', ['list', 'read'])
def test_saved_canvas_followup_keeps_each_result_and_call_in_both_orders(
    tmp_path, monkeypatch, workflow_first, direct_action,
):
    workflow = _workflow_with_canvas_page()
    page = {'id': 'direct-page', 'title': 'Existing page'}
    direct = ({'pages': [page], 'count': 1} if direct_action == 'list'
              else {'page_id': 'direct-page', 'title': 'Existing page'})
    arguments = {'limit': 1} if direct_action == 'list' else {'page_id': 'direct-page'}
    calls = [('workflow', workflow, _trace('workflow', 'run', workflow_id='report')),
             ('canvas', direct, _trace('canvas', direct_action, **arguments))]
    sections = _saved_prompt_sections(tmp_path, monkeypatch, calls if workflow_first else calls[::-1])
    canvas = sections['canvas']
    assert (canvas['candidates'][0]['id'] if direct_action == 'list' else canvas['page_id']) == 'direct-page'
    assert canvas['request'] == {'action': direct_action, **arguments}
    created, = sections['workflow']['canvas_results']
    assert created['page_id'] == 'workflow-page'
    assert created['workflow_step'] == 3
    assert created['request'] == {'action': 'create'}


def test_canvas_legacy_alias_is_never_bound_to_unrelated_direct_arguments():
    workflow = _workflow_with_canvas_page()
    aliases = followup.workflow_step_tool_results(workflow)
    compact = followup.extract_followup_data({
        'workflow': workflow, **aliases,
        '_tool_trace': [_trace('workflow', 'run', workflow_id='report'), _trace('canvas', 'list')],
    })
    assert compact['canvas']['page_id'] == 'workflow-page'
    assert compact['canvas']['request'] == {'action': 'create'}
    assert 'canvas_results' not in compact['workflow']


def test_canvas_distinct_direct_receipt_for_same_page_keeps_its_own_reference():
    workflow = _workflow_with_canvas_page()
    direct = {**workflow['results'][0]['data'], 'title': 'Updated by direct call'}
    compact = followup.extract_followup_data({
        'canvas': direct, 'workflow': workflow,
        '_tool_trace': [_trace('canvas', 'update', page_id='workflow-page'),
                        _trace('workflow', 'run', workflow_id='report')],
    })
    assert compact['canvas']['title'] == 'Updated by direct call'
    assert compact['canvas']['request']['action'] == 'update'
    assert compact['workflow']['canvas_results'][0]['title'] == 'Created report'


def test_repeated_canvas_results_keep_their_own_requests_and_workflow_iterations():
    workflow = _workflow_with_canvas_page()
    workflow['results'][0].pop('data')
    workflow['results'][0]['outputs'] = [
        {'ok': True, 'data': {'page_id': 'first-workflow-page'}},
        {'ok': False, 'data': {'page_id': 'failed-workflow-page'}},
        {'ok': True, 'data': {'page_id': 'last-workflow-page'}},
    ]
    data = {
        'canvas': [{'id': 'first-direct-page'}, {'id': 'last-direct-page'}],
        'workflow': workflow,
        '_tool_trace': [
            _trace('canvas', 'read', page_id='first-direct-page'),
            _trace('workflow', 'run', workflow_id='report'),
            {**_trace('canvas', 'read', page_id='failed-direct-page'), 'ok': False},
            _trace('canvas', 'append', page_id='last-direct-page'),
        ],
    }
    compact = followup.extract_followup_data(data)
    assert [(row['id'], row['request']['action']) for row in compact['canvas']['results']] == [
        ('first-direct-page', 'read'), ('last-direct-page', 'append'),
    ]
    assert [(row['page_id'], row['workflow_iteration']) for row in compact['workflow']['canvas_results']] == [
        ('first-workflow-page', 0), ('failed-workflow-page', 1), ('last-workflow-page', 2),
    ]
    assert compact['workflow']['canvas_results'][1]['ok'] is False
    capped = followup.extract_followup_data(data, max_candidates=1)
    assert capped['canvas']['results'][0]['id'] == 'last-direct-page'
    assert capped['canvas']['results_truncated'] is True
    assert capped['workflow']['canvas_results'][0]['page_id'] == 'last-workflow-page'
    assert capped['workflow']['canvas_results_truncated'] is True


@pytest.mark.parametrize('earlier_success', [True, False])
def test_cancelled_workflow_canvas_only_exposes_completed_references(earlier_success):
    workflow = _workflow_with_canvas_page()
    step = workflow['results'][0]
    step.pop('data')
    step['cancelled'] = True
    earlier = [{'ok': True, 'data': {'page_id': 'completed-page'}}] if earlier_success else []
    step['outputs'] = [*earlier, {'cancelled': True, 'data': {'page_id': 'cancelled-page'}}]
    compact = followup.extract_followup_data({'workflow': workflow, **followup.workflow_step_tool_results(workflow)})
    assert 'cancelled-page' not in json.dumps(compact)
    if earlier_success:
        assert compact['canvas']['page_id'] == 'completed-page'
    else:
        assert 'canvas' not in compact


@pytest.mark.parametrize('workflow_first', [True, False])
def test_saved_pdf_followup_keeps_direct_and_workflow_stash_provenance(
    tmp_path, monkeypatch, workflow_first,
):
    direct_source = 'stash://space_direct/f_original_pdf'
    direct_output = 'stash://space_direct/f_extracted_text'
    workflow_source = 'stash://space_workflow/f_original_pdf'
    workflow_output = 'stash://space_workflow/f_extracted_text'
    workflow = {'action': 'run', 'workflow_id': 'report', 'results': [{
        'step': 3, 'tool': 'pdf_read', 'ok': True,
        'data': {'stash_ref': workflow_output, 'text': 'Workflow extract'},
        '_workflow_source_arguments': {'action': 'extract_text', 'stash_ref': workflow_source},
    }]}
    direct = {'stash_ref': direct_output, 'text': 'Direct extract'}
    calls = [('workflow', workflow, _trace('workflow', 'run', workflow_id='report')),
             ('pdf_read', direct, _trace('pdf_read', 'extract_text', stash_ref=direct_source))]
    sections = _saved_prompt_sections(tmp_path, monkeypatch, calls if workflow_first else calls[::-1])

    assert sections['pdf_read']['stash_ref'] == direct_output
    assert sections['pdf_read']['request']['stash_ref'] == direct_source
    assert sections['pdf_read']['text_excerpt'] == 'Direct extract'
    workflow_pdf = sections['workflow']['tool_results']['pdf_read']
    assert workflow_pdf['stash_ref'] == workflow_output
    assert workflow_pdf['request']['stash_ref'] == workflow_source
    assert workflow_pdf['source_stash_ref'] == workflow_source
    assert workflow_pdf['text_excerpt'] == 'Workflow extract'


def test_workflow_collision_uses_the_projected_tool_key():
    def product(asin):
        return {'engine': 'amazon_product', 'asin': asin, 'results': [{'asin': asin, 'title': asin}]}

    compact = followup.extract_followup_data({
        'serpapi_amazon_search': product('DIRECT_ASIN'),
        'workflow': {'action': 'run', 'workflow_id': 'report', 'results': [
            {'step': 1, 'tool': 'serpapi_search', 'ok': True, 'data': product('WORKFLOW_ASIN')},
        ]},
    })

    assert compact['serpapi_amazon_search']['asin'] == 'DIRECT_ASIN'
    assert compact['workflow']['tool_results']['serpapi_amazon_search']['asin'] == 'WORKFLOW_ASIN'
    assert 'serpapi_search' not in compact


@pytest.mark.parametrize('workflow_first', [True, False])
def test_saved_equal_canvas_receipts_keep_distinct_read_and_create_actions(
    tmp_path, monkeypatch, workflow_first,
):
    workflow = _workflow_with_canvas_page()
    direct = workflow['results'][0]['data'].copy()
    calls = [('workflow', workflow, _trace('workflow', 'run', workflow_id='report')),
             ('canvas', direct, _trace('canvas', 'read', page_id='workflow-page'))]
    sections = _saved_prompt_sections(tmp_path, monkeypatch, calls if workflow_first else calls[::-1])

    assert sections['canvas']['page_id'] == 'workflow-page'
    assert sections['canvas']['request'] == {'action': 'read', 'page_id': 'workflow-page'}
    created, = sections['workflow']['canvas_results']
    assert created['page_id'] == 'workflow-page'
    assert created['request'] == {'action': 'create'}


@pytest.mark.parametrize('mixed', [True, False], ids=['mixed', 'workflow-only'])
@pytest.mark.parametrize('with_handle', [True, False], ids=['with-handle', 'error-only'])
def test_saved_failed_canvas_update_keeps_failure_and_known_page_handle(
    tmp_path, monkeypatch, mixed, with_handle,
):
    workflow = _workflow_with_canvas_page()
    workflow['results'][0] = {
        'step': 3, 'tool': 'canvas', 'action': 'update', 'ok': False,
        'error': 'The page update failed.',
    }
    if with_handle:
        workflow['results'][0]['data'] = {'page_id': 'existing-workflow-page'}
    calls = [('workflow', workflow, _trace('workflow', 'run', workflow_id='report'))]
    if mixed:
        direct = {'page_id': 'direct-page', 'title': 'Directly read page'}
        calls.append(('canvas', direct, _trace('canvas', 'read', page_id='direct-page')))
    sections = _saved_prompt_sections(tmp_path, monkeypatch, calls)

    if mixed:
        assert sections['canvas']['page_id'] == 'direct-page'
        assert sections['canvas']['request']['action'] == 'read'
        failed, = sections['workflow']['canvas_results']
    else:
        failed = sections['canvas']
    if with_handle:
        assert failed['page_id'] == 'existing-workflow-page'
    else:
        assert 'page_id' not in failed
    assert failed['request'] == {'action': 'update'}
    assert failed['workflow_step'] == 3
    assert failed['ok'] is False
    assert failed['error'] == 'The page update failed.'


def test_slash_workflow_preserves_canvas_failure_reported_in_payload():
    failed = {'page_id': 'existing-page', 'error': 'The page update failed.'}
    compact = followup.extract_followup_data({
        'workflow_id': 'report',
        'results': [{'step': 1, 'tool': 'canvas', 'action': 'update', 'ok': False, 'data': failed}],
        'canvas': failed,
    })

    assert compact['canvas'] == {**failed, 'ok': False, 'workflow_step': 1, 'request': {'action': 'update'}}
