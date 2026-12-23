import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from douban_weread import doubao_batch as batch, ego_handoff as cloud, ego_local as mac
from douban_weread.core.models import Edition
from douban_weread.inbox_wish import DoubanWishFlow
from douban_weread.providers.douban.interest import _HttpResponse

SID, ISBN = "35005045", "9787542669964"
URL = "https://book.douban.com/subject/" + SID + "/"
BOOK = batch.Book("夜晚的潜水艇", "陈春成", ISBN, douban_url=URL)
JOB = ["wish", SID, ISBN, BOOK.title, BOOK.author, ""]
EDITION = Edition(title=BOOK.title, authors=[BOOK.author], douban_id=SID, isbn=ISBN)


class PhaseTests(unittest.TestCase):
    def test_preflight_post_and_readback_rejections_are_distinct(self):
        for stage, index in (("interest", 0), ("auth", 1), ("post", 2), ("readback", 3)):
            with self.subTest(stage=stage):
                client = batch._BatchInterest(cookie="")
                client._validate_local_cookie = Mock(return_value=SimpleNamespace(ok=True,user_id="123"))
                responses = [_HttpResponse(200, '{"interest_status":null}', URL),
                             _HttpResponse(200, '{}', URL), _HttpResponse(200, '{"r":0}', URL),
                             _HttpResponse(200, '{"interest_status":"wish"}', URL)]
                responses[index] = _HttpResponse(403, "private", URL)
                client._transport = Mock(side_effect=responses)
                search = Mock()
                search.get_by_subject_id.return_value = EDITION
                search.search_by_title.return_value = [EDITION]
                history = Mock()
                history.find_title_candidates.return_value = []
                wish = DoubanWishFlow(search, client, history)
                row = {}
                batch._commit_wish(wish, EDITION, row)
                self.assertEqual(row["douban_error"]["stage"], stage)
                self.assertEqual(row["douban_error"]["mutation_attempted"], index >= 2)
                self.assertNotIn("private", str(row))

    def test_only_403_qualified_and_safe_modes(self):
        rows = [dict(douban="write_error", douban_error=dict(stage=stage, http_status=status))
                for stage, status in [("search",403), ("detail",403), ("post",403), ("readback",403),
                                      ("detail",418), ("search",429), ("weread",403)]]
        rows.append(dict(douban="choose", douban_error=dict(stage="detail",http_status=403)))
        books = [batch.Book(str(i)) for i in range(len(rows))]
        with patch.object(cloud, "sign", return_value="test") as signer:
            cloud.attach(rows, books, "123", None)
        self.assertEqual([job[0] for job in signer.call_args.args[0]], ["wish", "wish", "check", "check"])
        self.assertEqual(sum("local_handoff" in r for r in rows), 1)
        self.assertEqual(sum("douban_local" in r for r in rows), 4)

    def test_dry_run_never_signs_and_weread_still_works(self):
        import io
        from contextlib import redirect_stdout
        search = batch._BatchDoubanSearch(transport=lambda *_: SimpleNamespace(status=403, body=""))
        provider = Mock()
        provider.search_books.return_value = []
        with patch.dict(os.environ, {"DOUBAN_EGO_HANDOFF": "1"}, clear=True), \
             patch.object(batch, "_BatchDoubanSearch", return_value=search), \
             patch.object(batch, "_catalog_provider", return_value=provider), \
             patch.object(batch.sys, "stdin", io.StringIO(json.dumps([vars(BOOK)]))), \
             patch.object(cloud, "attach") as attach, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(batch.main([]), 0)
        self.assertEqual(json.loads(out.getvalue())[0]["weread"], "not_found")
        attach.assert_not_called()

    def test_apply_403_includes_one_handoff_without_losing_weread(self):
        import io
        from contextlib import redirect_stdout
        search = batch._BatchDoubanSearch(transport=lambda *_: SimpleNamespace(status=403, body=""))
        provider = Mock()
        provider.search_books.return_value = []
        with patch.dict(os.environ, {"DOUBAN_EGO_HANDOFF": "1"}, clear=True), \
             patch.object(batch, "_BatchDoubanSearch", return_value=search), \
             patch.object(batch, "_catalog_provider", return_value=provider), \
             patch.object(batch, "omni_client_if_available", return_value=None), \
             patch.object(batch, "DoubanWishFlow"), \
             patch.object(batch.sys, "stdin", io.StringIO(json.dumps([vars(BOOK), vars(BOOK)]))), \
             patch.object(cloud, "sign", return_value="test"), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(batch.main(["--apply"]), 0)
        row, = json.loads(out.getvalue())
        self.assertEqual((row["weread"],row["local_handoff"]), ("not_found","test"))

    def test_disambiguation_and_invalid_isbn(self):
        s = Mock()
        s.search_by_title.return_value = [EDITION, Edition(title=BOOK.title, douban_id="2")]
        with self.assertRaises(ValueError):
            mac.resolve(batch.Book(BOOK.title), s)
        with self.assertRaises(ValueError):
            mac.describe(Edition(title=BOOK.title, douban_id="2", isbn="9787542669960"))
        with self.assertRaises(ValueError):
            mac.resolve(batch.Book(BOOK.title, subject_id="3"), s)

    def test_existing_history_and_other_editions_fail_closed(self):
        s, h = Mock(), Mock()
        s.get_by_subject_id.return_value = EDITION
        h.get.return_value = SimpleNamespace(state="do")
        self.assertFalse(mac.plan(BOOK, "wish", s, h)[2])
        h.get.return_value = None
        h.find_title_candidates.return_value = [SimpleNamespace(subject_id="2")]
        with self.assertRaises(ValueError):
            mac.plan(BOOK, "wish", s, h)
        h.status.return_value.complete = False
        with self.assertRaises(ValueError):
            mac.plan(BOOK, "wish", s, h)


@unittest.skipUnless(shutil.which("node"), "Node is optional on non-handoff installations")
class SignedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.key = Path(self.tmp.name)/"sign.pem"
        self.pub = cloud.public_key(self.key)
        self.token = cloud.sign([JOB], "123", self.key)
        self.db = mac.database(":memory:")
        self.addCleanup(self.db.close)
        self.s, self.h = Mock(), Mock()
        self.s.get_by_subject_id.return_value = EDITION
        self.s.search_by_title.return_value = [EDITION]
        self.h.get.return_value = None
        self.h.find_title_candidates.return_value = []

    def execute(self, browser, **kw):
        return mac.process(self.db, self.pub, browser=browser, search_factory=lambda:self.s, history=self.h, **kw)

    def test_tamper_wrong_public_key_and_expiry(self):
        fields = self.token.split(".")
        fields[1] = ("a" if fields[1][0] != "a" else "b") + fields[1][1:]
        with self.assertRaises(ValueError):
            cloud.verify(".".join(fields),self.pub)
        with self.assertRaises(ValueError):
            cloud.verify(self.token,cloud.public_key(self.key.with_suffix(".other")))
        with self.assertRaises(ValueError):
            cloud.verify(cloud.sign([JOB],"123",self.key,now=1),self.pub)
        self.key.chmod(0o644)
        with self.assertRaises(ValueError):
            cloud.sign([JOB],"123",self.key)

    def test_replay_is_idempotent(self):
        b = Mock(return_value="added_verified")
        for _ in range(2):
            mac.receive(self.db, ["some text","inline "+self.token+" "+self.token], self.pub)
            self.execute(b)
        b.assert_called_once()
        self.assertTrue(b.call_args.args[0]["write"])
        self.h.set_state.assert_called_once_with(SID, BOOK.title, "wish")

    def test_human_requires_explicit_resume_and_uncertain_post_is_read_only(self):
        mac.receive(self.db,[self.token],self.pub)
        b = Mock(side_effect=["human_check","wish"])
        self.assertEqual(self.execute(b), "human_check")
        self.assertEqual(self.execute(b), "human_check")
        b.assert_called_once()
        self.execute(b,resume=True)
        self.assertFalse(b.call_args.args[0]["write"])
        self.assertTrue(b.call_args.args[0]["resume"])

    def test_crash_recovery_never_resubmits(self):
        mac.receive(self.db,[self.token],self.pub)
        self.db.execute("UPDATE jobs SET state='checking'")
        b = Mock(return_value="empty")
        self.execute(b)
        self.assertFalse(b.call_args.args[0]["write"])
        self.h.set_state.assert_not_called()

    def test_ignores_user_text_and_exports_only_fixed_session(self):
        result = SimpleNamespace(returncode=0,stdout=json.dumps([{"query":self.token,"response":"ok"}]).encode())
        with patch("subprocess.run",return_value=result) as cli:
            self.assertEqual(mac.excerpts("123"),["ok"])
        self.assertEqual(cli.call_args.args[0][1:],["--export","123"])

    def test_simulated_browser_states(self):
        js = mac.JS.read_text() + r"""
const assert=require("node:assert/strict");
const tag=require("node:crypto").createHash("sha256").update("douban-wish-v1/123").digest("hex").slice(0,24);
const job={account:tag,target:{id:"1"},others:[],write:true};
async function simulate(state,opts={}){
 let n=0,save=0;
 const p={goto:async()=>{},click:async s=>{n++;if(s.includes('save'))save++},
   snapshot:async()=>opts.block?'豆瓣安全验证':'添加收藏：我想读这本书 保存 '+["想读","在读","读过"].map(x=>'loc=role:button[name="'+x+'"]').join(),
   evaluate:async(f,b)=>!b?(opts.uid||"123"):typeof b==="string"?!opts.dirty:{text:state,login:true,match:!opts.wrong},
   waitForSelector:async()=>{}, waitForFunction:async()=>{},reload:async()=>{if(!opts.fail)state="我想读这本书"}};
 const r=await onPage(p,job);return [r,n,save];
}
(async()=>{
for(const [input,expected] of [["我想读这本书","wish"],["我在读这本书","reading"],["我读过这本书","read"]])
  assert.deepEqual(await simulate(input),[expected,0,0]);
assert.deepEqual(await simulate("",{uid:"321"}),["account_mismatch",0,0]);
assert.deepEqual(await simulate("",{block:true}),["human",0,0]);
assert.deepEqual(await simulate("",{wrong:true}),["version_conflict",0,0]);
assert.deepEqual(await simulate("",{dirty:true}),["review",1,0]);
assert.deepEqual(await simulate("",{fail:true}),["unverified",2,1]);
assert.deepEqual(await simulate(""),["added_verified",2,1]);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        subprocess.run(["node","-"],input=js,text=True,check=True)
