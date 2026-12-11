"""Merge with Bitbucket's merge queue active.

With a merge queue on the destination branch, `POST .../merge` no longer
merges: it puts the pull request in the queue and answers 202 with a link to
a task-status resource. The queue then tests the pull request on top of the
destination branch and merges it on its own, or drops it from the queue.

What the bot must do about it:

* tell "merged" (200) from "queued" (202) and not crash on an empty 202 body;
* say so on the pull request once, and never call merge again for a commit
  that is already queued or that the queue rejected (otherwise a rejected
  pull request, still open and still green, would be re-queued every pass);
* try again when a new commit arrives;
* warn once when a pull request stays queued for too long.

Without a queue nothing changes: 200 is still "merged" and an error is still
"El automerge falló".
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import comments as render  # noqa: E402
from approvals import OwnershipReport  # noqa: E402
from bitbucket import BitbucketClient, BitbucketError, MergeResult  # noqa: E402
from bot import (ACTION_FAILED, ACTION_MERGED, ACTION_QUEUED,  # noqa: E402
                 ACTION_WAITING, Automerge, Decision, GateFacts)
from comments import CommentJournal  # noqa: E402
from config import Config  # noqa: E402
from pipelines import STATE_SUCCESS, PipelineStatus  # noqa: E402

HEAD = "a1b2c3d4e5f6" + "0" * 28
NEW_HEAD = "ffffeeeedddd" + "0" * 28
BASE = "https://api.bitbucket.org/2.0"
STATUS_PREFIX = BASE + "/repositories/tw/tw-odoo/pullrequests/7/merge/task-status/"
STATUS_URL = STATUS_PREFIX + "{abc}"
NEW_STATUS_URL = STATUS_PREFIX + "{def}"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def pull_request(head=HEAD):
    return {
        "id": 7, "title": "feat: algo", "state": "OPEN",
        "source": {"branch": {"name": "feature/x"}, "commit": {"hash": head}},
        "destination": {"branch": {"name": "develop"}},
        "author": {"display_name": "Autor"},
        "participants": [],
    }


class FakeClient:
    """Just the calls `_merge` makes, recording what the bot did."""

    repository = "tw-odoo"

    def __init__(self, merge=None, merge_error=None, task=None, task_error=None,
                 head=HEAD, comments=None):
        self.merge_result = merge
        self.merge_error = merge_error
        self.task = task
        self.task_error = task_error
        self.head = head
        self.comments = list(comments or [])
        self.merge_calls = 0
        self.status_calls = []

    def task_status_prefix(self, pr_id):
        return "{}/repositories/tw/tw-odoo/pullrequests/{}/merge/task-status/".format(BASE, pr_id)

    # pull request
    def get_pull_request(self, pr_id):
        return pull_request(self.head)

    def merge_pull_request(self, pr_id, message, strategy, close_source_branch):
        self.merge_calls += 1
        if self.merge_error:
            raise self.merge_error
        return self.merge_result

    def get_merge_task_status(self, url):
        self.status_calls.append(url)
        if self.task_error:
            raise self.task_error
        return self.task

    def keys_count(self, key):
        return self.keys().count(key)

    # comments
    def list_comments(self, pr_id):
        return list(self.comments)

    def create_comment(self, pr_id, text):
        comment = {"id": len(self.comments) + 1, "content": {"raw": text},
                   "created_on": NOW.isoformat()}
        self.comments.append(comment)
        return comment

    def update_comment(self, pr_id, comment_id, text):
        for comment in self.comments:
            if comment["id"] == comment_id:
                comment["content"]["raw"] = text
        return {}

    def keys(self):
        return [render.key_of(c["content"]["raw"]) for c in self.comments]


def existing(key, body="", created_on=NOW):
    """A comment the bot wrote on an earlier pass."""
    return {"id": 100 + len(key), "created_on": created_on.isoformat(),
            "content": {"raw": "{}\n\n{}".format(body, render.marker(key))}}


class MergeQueueCase(unittest.TestCase):
    def setUp(self):
        self.config = Config.from_dict({"bitbucket": {"workspace": "tw", "repository": "tw-odoo"}})

    def run_merge(self, client, now=NOW):
        bot = Automerge(self.config, client, clock=lambda: now)
        facts = GateFacts(
            target=self.config.targets[0],
            pipeline=PipelineStatus(state=STATE_SUCCESS, commit=client.head),
            report=OwnershipReport(requirements=[], author={}, approvers=[]),
            approvals_counted=1)
        decision = Decision(pr_id=7, title="feat: algo", action=ACTION_WAITING, facts=facts)
        journal = CommentJournal(client, 7)
        return bot._merge(pull_request(client.head), journal, decision)

    # 1
    def test_01_sin_fila_200_comenta_mergeado(self):
        client = FakeClient(merge=MergeResult(merged=True))
        decision = self.run_merge(client)
        self.assertEqual(decision.action, ACTION_MERGED)
        self.assertIn(render.KEY_MERGED, client.keys())

    # 2
    def test_02_rechazo_4xx_comenta_fallo_como_hoy(self):
        client = FakeClient(merge_error=BitbucketError("conflict", status=409))
        decision = self.run_merge(client)
        self.assertEqual(decision.action, ACTION_FAILED)
        self.assertIn("merge-failed:" + HEAD[:12], client.keys())

    # 3
    def test_03_202_sin_cuerpo_comenta_en_la_fila(self):
        client = FakeClient(merge=MergeResult(queued=True, status_url=STATUS_URL))
        decision = self.run_merge(client)
        self.assertEqual(decision.action, ACTION_QUEUED)
        self.assertIn("queued:" + HEAD[:12], client.keys())
        self.assertNotIn(render.KEY_MERGED, client.keys())
        self.assertIn(STATUS_URL, client.comments[-1]["content"]["raw"])

    # 5
    def test_05_en_la_fila_pendiente_no_vuelve_a_llamar_merge(self):
        client = FakeClient(task={"task_status": "PENDING"},
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", STATUS_URL))])
        decision = self.run_merge(client)
        self.assertEqual(client.merge_calls, 0)
        self.assertEqual(client.status_calls, [STATUS_URL])
        self.assertEqual(decision.action, ACTION_QUEUED)
        self.assertEqual(len(client.comments), 1, "No comenta de nuevo.")

    # 6
    def test_06_la_fila_termino_bien_comenta_mergeado_una_vez(self):
        client = FakeClient(task={"task_status": "SUCCESS"},
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", STATUS_URL))])
        self.assertEqual(self.run_merge(client).action, ACTION_MERGED)
        self.run_merge(client)
        self.assertEqual(client.keys().count(render.KEY_MERGED), 1)
        self.assertEqual(client.merge_calls, 0)

    # 7
    def test_07_la_fila_rechazo_comenta_una_vez(self):
        client = FakeClient(task={"task_status": "FAILED"},
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", STATUS_URL))])
        self.assertEqual(self.run_merge(client).action, ACTION_WAITING)
        self.run_merge(client)
        self.assertEqual(client.keys().count("queue-rejected:" + HEAD[:12]), 1)

    # 15
    def test_15_estado_403_o_404_no_es_rechazo(self):
        for status in (403, 404, None):
            client = FakeClient(task_error=BitbucketError("x", status=status),
                                comments=[existing("queued:" + HEAD[:12],
                                                   render.render_queued("develop", STATUS_URL))])
            decision = self.run_merge(client)
            self.assertEqual(decision.action, ACTION_QUEUED, status)
            self.assertNotIn("queue-rejected:" + HEAD[:12], client.keys(), status)
            self.assertEqual(client.merge_calls, 0, status)

    # 8
    def test_08_rechazada_mismo_commit_no_la_vuelve_a_encolar(self):
        client = FakeClient(merge=MergeResult(queued=True, status_url=STATUS_URL),
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", STATUS_URL)),
                                      existing("queue-rejected:" + HEAD[:12], "rechazada")])
        for _ in range(3):
            decision = self.run_merge(client)
        self.assertEqual(client.merge_calls, 0)
        self.assertEqual(client.status_calls, [])
        # 17: esperando un commit nuevo, no "falló" (la CLI no sale con 1).
        self.assertEqual(decision.action, ACTION_WAITING)

    # 9
    def test_09_rechazada_con_commit_nuevo_reintenta(self):
        client = FakeClient(merge=MergeResult(queued=True, status_url=STATUS_URL), head=NEW_HEAD,
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", STATUS_URL)),
                                      existing("queue-rejected:" + HEAD[:12], "rechazada")])
        decision = self.run_merge(client)
        self.assertEqual(client.merge_calls, 1)
        self.assertEqual(decision.action, ACTION_QUEUED)
        self.assertIn("queued:" + NEW_HEAD[:12], client.keys())

    # 11
    def test_11_pendiente_mucho_tiempo_avisa_una_vez(self):
        hace_7h = NOW - timedelta(hours=7)
        client = FakeClient(task={"task_status": "PENDING"},
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", STATUS_URL), hace_7h)])
        self.run_merge(client)
        self.run_merge(client)
        self.assertEqual(client.keys().count("queue-stale:" + HEAD[:12]), 1)

    def test_11b_pendiente_poco_tiempo_no_avisa(self):
        hace_1h = NOW - timedelta(hours=1)
        client = FakeClient(task={"task_status": "PENDING"},
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", STATUS_URL), hace_1h)])
        self.run_merge(client)
        self.assertNotIn("queue-stale:" + HEAD[:12], client.keys())

    # 12
    def test_12_url_ajena_en_comentario_falso_no_se_llama(self):
        falso = "<!-- queue-status-url: https://attacker.example/x -->"
        client = FakeClient(task={"task_status": "PENDING"},
                            comments=[existing("queued:" + HEAD[:12], falso)])
        decision = self.run_merge(client)
        self.assertEqual(client.status_calls, [])
        self.assertEqual(decision.action, ACTION_QUEUED)
        # Tampoco una URL que imite el dominio con otra PR.
        otra_pr = "<!-- queue-status-url: {} -->".format(
            STATUS_PREFIX.replace("/pullrequests/7/", "/pullrequests/8/") + "{x}")
        client = FakeClient(comments=[existing("queued:" + HEAD[:12], otra_pr)])
        self.run_merge(client)
        self.assertEqual(client.status_calls, [])

    # 14
    def test_14_sin_enlace_y_vencido_reintenta_merge_una_vez(self):
        hace_7h = NOW - timedelta(hours=7)
        client = FakeClient(merge=MergeResult(queued=True, status_url=NEW_STATUS_URL),
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", None), hace_7h)])
        self.run_merge(client)
        self.run_merge(client)
        self.run_merge(client)
        self.assertEqual(client.merge_calls, 1, "Reintenta una sola vez por commit.")
        self.assertEqual(client.keys_count("queue-stale:" + HEAD[:12]), 1)
        queued = [c for c in client.comments
                  if render.key_of(c["content"]["raw"]) == "queued:" + HEAD[:12]]
        self.assertIn(NEW_STATUS_URL, queued[0]["content"]["raw"], "Guarda el enlace nuevo.")

    def test_14b_sin_enlace_pero_reciente_no_reintenta(self):
        client = FakeClient(merge=MergeResult(queued=True, status_url=NEW_STATUS_URL),
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", None))])
        self.assertEqual(self.run_merge(client).action, ACTION_QUEUED)
        self.assertEqual(client.merge_calls, 0)

    def test_14c_reintento_que_mergea_comenta_mergeado(self):
        hace_7h = NOW - timedelta(hours=7)
        client = FakeClient(merge=MergeResult(merged=True),
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", None), hace_7h)])
        self.assertEqual(self.run_merge(client).action, ACTION_MERGED)
        self.assertIn(render.KEY_MERGED, client.keys())

    # 16
    def test_16_estado_que_no_es_json_no_corta_la_pasada(self):
        client = FakeClient(task=None,
                            comments=[existing("queued:" + HEAD[:12],
                                               render.render_queued("develop", STATUS_URL))])
        self.assertEqual(self.run_merge(client).action, ACTION_QUEUED)
        self.assertNotIn("queue-rejected:" + HEAD[:12], client.keys())

    # 19
    def test_19_texto_nombra_la_rama_real(self):
        texto = render.render_queued("release/2.1", STATUS_URL)
        self.assertIn("release/2.1", texto)
        self.assertNotIn("develop", texto)

    # 20
    def test_20_fecha_con_5_decimales(self):
        from bot import _parse_time
        parsed = _parse_time("2026-12-10T12:00:00.12345+00:00")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, timezone.utc)
        self.assertIsNotNone(_parse_time("2026-12-10T12:00:00Z"))
        self.assertIsNone(_parse_time("no es fecha"))

    # 18
    def test_18_queue_stale_hours_invalido_falla_al_cargar(self):
        from config import ConfigError
        base = {"bitbucket": {"workspace": "tw", "repository": "tw-odoo"}}
        for malo in ("6h", -1, True):
            with self.assertRaises(ConfigError, msg=repr(malo)):
                Config.from_dict(dict(base, merge={"queue_stale_hours": malo}))
        Config.from_dict(dict(base, merge={"queue_stale_hours": 0}))

    # 10
    def test_10_dry_run_no_llama_merge_ni_comenta(self):
        config = Config.from_dict({"bitbucket": {"workspace": "tw", "repository": "tw-odoo"},
                                   "dry_run": True})
        client = FakeClient(merge=MergeResult(queued=True, status_url=STATUS_URL))
        bot = Automerge(config, client, clock=lambda: NOW)
        facts = GateFacts(
            target=config.targets[0],
            pipeline=PipelineStatus(state=STATE_SUCCESS, commit=HEAD),
            report=OwnershipReport(requirements=[], author={}, approvers=[]),
            approvals_counted=1)
        with mock.patch.object(Automerge, "_gather", return_value=facts):
            bot.process(pull_request())
        self.assertEqual(client.merge_calls, 0)
        self.assertEqual(client.comments, [])


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = "" if body is None else str(body)

    def json(self):
        if self._body is None:
            raise ValueError("empty body")
        return self._body


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.headers = {}
        self.auth = None

    def request(self, method, url, **kwargs):
        return self.response


class MergeResponseCase(unittest.TestCase):
    """The client tells the three answers of the merge endpoint apart."""

    def client(self, response):
        return BitbucketClient("tw", "tw-odoo", "https://api.bitbucket.org/2.0",
                               session=FakeSession(response))

    def test_200_es_mergeado(self):
        result = self.client(FakeResponse(200, {"state": "MERGED"})).merge_pull_request(
            7, "m", "merge_commit", True)
        self.assertTrue(result.merged)
        self.assertFalse(result.queued)

    # 3
    def test_202_sin_cuerpo_es_encolado_con_location(self):
        result = self.client(FakeResponse(202, None, {"Location": STATUS_URL})).merge_pull_request(
            7, "m", "merge_commit", True)
        self.assertTrue(result.queued)
        self.assertFalse(result.merged)
        self.assertEqual(result.status_url, STATUS_URL)

    # 4
    def test_202_con_cuerpo_toma_solo_un_enlace_de_task_status(self):
        body = {"task_status": "PENDING", "links": {"self": {"href": STATUS_URL}}}
        result = self.client(FakeResponse(202, body)).merge_pull_request(
            7, "m", "merge_commit", True)
        self.assertTrue(result.queued)
        self.assertEqual(result.status_url, STATUS_URL)

    # 13
    def test_13_202_con_enlace_de_la_pr_no_lo_guarda(self):
        body = {"links": {"self": {"href": BASE + "/repositories/tw/tw-odoo/pullrequests/7"}}}
        result = self.client(FakeResponse(202, body)).merge_pull_request(
            7, "m", "merge_commit", True)
        self.assertTrue(result.queued)
        self.assertIsNone(result.status_url)

    # 16
    def test_16_estado_no_json_devuelve_none(self):
        self.assertIsNone(self.client(FakeResponse(200, None)).get_merge_task_status(STATUS_URL))

    def test_prefijo_de_estado_es_el_de_la_pr(self):
        self.assertEqual(self.client(FakeResponse(200, {})).task_status_prefix(7), STATUS_PREFIX)


# -- cerrar las PRs que mergeó la fila (21-32) --------------------------------

MERGE_COMMIT = "9f9f9f9f9f9f" + "0" * 28


def merged_pull_request(state="MERGED", head=HEAD):
    pr = pull_request(head)
    pr["state"] = state
    pr["merge_commit"] = {"hash": MERGE_COMMIT}
    return pr


class QueueClient(FakeClient):
    """FakeClient que además lista PRs y sabe devolver una PR ya mergeada."""

    def __init__(self, pr=None, open_prs=(), merged_prs=(), **kw):
        super().__init__(**kw)
        self.pr = pr
        self.open_prs = list(open_prs)
        self.merged_prs = list(merged_prs)
        self.merged_queries = []

    def get_pull_request(self, pr_id):
        return self.pr if self.pr is not None else pull_request(self.head)

    def list_open_pull_requests(self, branches):
        return list(self.open_prs)

    def list_recently_merged_pull_requests(self, branches, since):
        self.merged_queries.append((list(branches), since))
        return list(self.merged_prs)


def status_text(client):
    for comment in client.comments:
        if render.key_of(comment["content"]["raw"]) == render.KEY_STATUS:
            return comment["content"]["raw"]
    return ""


class MergedByQueueCase(unittest.TestCase):
    def setUp(self):
        self.base = {"bitbucket": {"workspace": "tw", "repository": "tw-odoo"}}

    def bot(self, client, **extra):
        return Automerge(Config.from_dict(dict(self.base, **extra)), client, clock=lambda: NOW)

    def queued_comment(self):
        return existing("queued:" + HEAD[:12], render.render_queued("develop", STATUS_URL))

    # 21
    def test_21_mergeada_por_la_fila_comenta_mergeado_una_vez(self):
        client = QueueClient(comments=[self.queued_comment()])
        decision = self.bot(client).process(merged_pull_request())
        self.assertEqual(decision.action, ACTION_MERGED)
        self.assertEqual(client.keys().count(render.KEY_MERGED), 1)
        merged = [c for c in client.comments
                  if render.key_of(c["content"]["raw"]) == render.KEY_MERGED][0]["content"]["raw"]
        self.assertIn("develop", merged)
        self.assertIn("fila de merge", merged)
        self.assertIn(MERGE_COMMIT[:12], merged)
        self.assertIn("fila de merge", status_text(client))
        self.assertNotIn("Mergeando ahora", status_text(client))
        self.assertEqual(client.merge_calls, 0)

    # 22
    def test_22_pasadas_siguientes_no_repiten(self):
        client = QueueClient(comments=[self.queued_comment()])
        bot = self.bot(client)
        bot.process(merged_pull_request())
        antes = len(client.comments)
        segunda = bot.process(merged_pull_request())
        self.assertEqual(len(client.comments), antes)
        self.assertNotEqual(segunda.action, ACTION_MERGED)

    # 23
    def test_23_mergeada_a_mano_sin_fila_no_comenta(self):
        client = QueueClient()
        decision = self.bot(client).process(merged_pull_request())
        self.assertEqual(client.comments, [])
        self.assertNotEqual(decision.action, ACTION_MERGED)

    # 24
    def test_24_mergeada_por_el_bot_sin_fila_no_duplica(self):
        client = QueueClient(comments=[existing(render.KEY_MERGED, "Mergeado en develop")])
        self.bot(client).process(merged_pull_request())
        self.assertEqual(len(client.comments), 1)

    # 25
    def test_25_declinada_con_fila_no_comenta_mergeado(self):
        client = QueueClient(comments=[self.queued_comment()])
        decision = self.bot(client).process(merged_pull_request(state="DECLINED"))
        self.assertNotIn(render.KEY_MERGED, client.keys())
        self.assertNotEqual(decision.action, ACTION_MERGED)

    # 26
    def test_26_dry_run_no_comenta(self):
        client = QueueClient(comments=[self.queued_comment()])
        self.bot(client, dry_run=True).process(merged_pull_request())
        self.assertEqual(len(client.comments), 1)

    # 27
    def test_27_on_merge_desactivado_no_comenta_mergeado(self):
        client = QueueClient(comments=[self.queued_comment()])
        self.bot(client, comments={"on_merge": False}).process(merged_pull_request())
        self.assertNotIn(render.KEY_MERGED, client.keys())

    # 28
    def test_28_run_procesa_abiertas_y_mergeadas_recientes(self):
        client = QueueClient(merged_prs=[merged_pull_request()], comments=[self.queued_comment()])
        decisions = self.bot(client).run()
        self.assertEqual([d.action for d in decisions], [ACTION_MERGED])
        branches, since = client.merged_queries[0]
        self.assertEqual(branches, ["develop"])
        self.assertEqual(since, NOW - timedelta(hours=24))
        # con --pr de una PR que ya mergeó la fila, la cierra igual
        client = QueueClient(pr=merged_pull_request(), comments=[self.queued_comment()])
        self.assertEqual([d.action for d in self.bot(client).run([7])], [ACTION_MERGED])
        self.assertEqual(client.merged_queries, [], "Con --pr no lista nada más.")

    # 30
    def test_30_checklist_en_la_fila(self):
        client = QueueClient(task={"task_status": "PENDING"}, comments=[self.queued_comment()])
        self.run_process(client)
        self.assertIn("En la fila de merge", status_text(client))
        self.assertNotIn("Mergeando ahora", status_text(client))

    # 31
    def test_31_checklist_en_la_misma_pasada_que_entra(self):
        client = QueueClient(merge=MergeResult(queued=True, status_url=STATUS_URL))
        self.run_process(client)
        self.assertIn("queued:" + HEAD[:12], client.keys())
        self.assertIn("En la fila de merge", status_text(client))
        self.assertNotIn("Mergeando ahora", status_text(client))

    # 32
    def test_32_checklist_rechazada_por_la_fila(self):
        client = QueueClient(comments=[self.queued_comment(),
                                       existing("queue-rejected:" + HEAD[:12], "rechazada")])
        self.run_process(client)
        self.assertIn("La fila rechazó este commit", status_text(client))
        self.assertNotIn("Mergeando ahora", status_text(client))

    def run_process(self, client):
        bot = self.bot(client)
        facts = GateFacts(
            target=bot.config.targets[0],
            pipeline=PipelineStatus(state=STATE_SUCCESS, commit=HEAD),
            report=OwnershipReport(requirements=[], author={}, approvers=[]),
            approvals_counted=1)
        with mock.patch.object(Automerge, "_gather", return_value=facts):
            return bot.process(pull_request())


class CapturingSession(FakeSession):
    def __init__(self, response):
        super().__init__(response)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.response


class MergedListCase(unittest.TestCase):
    # 29
    def test_29_consulta_de_mergeadas_recientes(self):
        session = CapturingSession(FakeResponse(200, {"values": [{"id": 616}]}))
        client = BitbucketClient("tw", "tw-odoo", BASE, session=session)
        prs = client.list_recently_merged_pull_requests(["develop"], NOW - timedelta(hours=24))
        self.assertEqual([pr["id"] for pr in prs], [616])
        query = session.calls[0][2]["params"]["q"]
        self.assertIn('state="MERGED"', query)
        self.assertIn('destination.branch.name="develop"', query)
        self.assertIn("updated_on >= 2026-12-09T12:00:00", query)


# -- arreglos del /code-review (33-40) ---------------------------------------

class CountingClient(QueueClient):
    """QueueClient que cuenta las lecturas de comentarios y puede fallar en una PR."""

    def __init__(self, fail_pr=None, **kw):
        super().__init__(**kw)
        self.fail_pr = fail_pr
        self.comment_reads = []

    def list_comments(self, pr_id):
        self.comment_reads.append(pr_id)
        if pr_id == self.fail_pr:
            raise BitbucketError("boom", status=500)
        return super().list_comments(pr_id)


class ReviewFixesCase(unittest.TestCase):
    setUp = MergedByQueueCase.setUp
    bot = MergedByQueueCase.bot
    queued_comment = MergedByQueueCase.queued_comment
    run_process = MergedByQueueCase.run_process

    # 33
    def test_33_success_con_la_pr_abierta_deja_checklist_mergeado(self):
        client = QueueClient(task={"task_status": "SUCCESS"}, comments=[self.queued_comment()])
        decision = self.run_process(client)
        self.assertEqual(decision.action, ACTION_MERGED)
        self.assertIn("Mergeado en `develop`", status_text(client))
        self.assertNotIn("En la fila de merge", status_text(client))

    # 34
    def test_34_error_en_una_mergeada_no_falla_la_pasada(self):
        otra = merged_pull_request()
        otra["id"] = 8
        client = CountingClient(fail_pr=8, merged_prs=[otra, merged_pull_request()],
                                comments=[self.queued_comment()])
        decisions = self.bot(client).run()
        self.assertEqual([(d.pr_id, d.action) for d in decisions], [(7, ACTION_MERGED)])
        self.assertNotIn(ACTION_FAILED, [d.action for d in decisions])

    # 35
    def test_35_rechazada_y_mergeada_a_mano_no_comenta(self):
        client = QueueClient(comments=[self.queued_comment(),
                                       existing("queue-rejected:" + HEAD[:12], "rechazada")])
        decision = self.bot(client).process(merged_pull_request())
        self.assertEqual(len(client.comments), 2)
        self.assertNotEqual(decision.action, ACTION_MERGED)
        self.assertNotIn("tests pasaron", render.render_merged_by_queue(merged_pull_request()))

    # 36
    def test_36_sin_comentarios_o_en_seco_es_omitida(self):
        for extra in ({"comments": {"on_merge": False, "status_summary": False}},
                      {"dry_run": True}):
            client = QueueClient(comments=[self.queued_comment()])
            bot = self.bot(client, **extra)
            for _ in range(2):
                self.assertNotEqual(bot.process(merged_pull_request()).action, ACTION_MERGED,
                                    repr(extra))

    # 38
    def test_38_watch_no_relee_una_mergeada_ya_decidida(self):
        client = CountingClient(merged_prs=[merged_pull_request()])  # mergeada a mano
        bot = self.bot(client)
        bot.run()
        bot.run()
        self.assertEqual(client.comment_reads.count(7), 1)

    # 39
    def test_39_mergeada_a_rama_manual_o_ajena_no_comenta(self):
        for destino in ("main", "feature/otra"):
            pr = merged_pull_request()
            pr["destination"] = {"branch": {"name": destino}}
            client = QueueClient(comments=[self.queued_comment()])
            self.bot(client).process(pr)
            self.assertEqual(len(client.comments), 1, destino)

    # 40
    def test_40_en_la_fila_con_requisito_pendiente_muestra_pendientes(self):
        client = QueueClient(task={"task_status": "PENDING"}, comments=[self.queued_comment()])
        bot = self.bot(client)
        facts = GateFacts(
            target=bot.config.targets[0],
            pipeline=PipelineStatus(state=STATE_SUCCESS, commit=HEAD),
            report=OwnershipReport(requirements=[], author={}, approvers=[]),
            approvals_counted=0)
        with mock.patch.object(Automerge, "_gather", return_value=facts):
            bot.process(pull_request())
        self.assertNotIn("En la fila de merge", status_text(client))
        self.assertIn("Todavía no mergeo", status_text(client))


class EscapeCase(unittest.TestCase):
    # 37
    def test_37_rama_con_comillas_va_escapada(self):
        session = CapturingSession(FakeResponse(200, {"values": []}))
        client = BitbucketClient("tw", "tw-odoo", BASE, session=session)
        client.list_recently_merged_pull_requests(['rel"x'], NOW)
        client.list_open_pull_requests(['rel"x'])
        for call in session.calls:
            self.assertIn('destination.branch.name="rel\\"x"', call[2]["params"]["q"])


if __name__ == "__main__":
    unittest.main()
