import json, os, time, traceback
from unittest.mock import patch
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
import publishing_scheduler as scheduler
import facebook_story_publishing as fb

def event(path, kind, **data):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"event": kind, **data}, ensure_ascii=True) + "\n"); f.flush()

class FactoryProxy:
    def __init__(self, real, log): self.real, self.log = real, log
    def __call__(self):
        db=self.real(); original=db.commit; original_flush=db.flush; original_execute=db.execute; original_scalar=db.scalar; original_scalars=db.scalars
        def execute(*args,**kwargs):
            try: return original_execute(*args,**kwargs)
            except Exception as exc:
                event(self.log,"acknowledgement_failure",exception=type(exc).__name__,message=str(exc)[:512]); raise
        db.execute=execute
        def scalar(*args,**kwargs):
            try: return original_scalar(*args,**kwargs)
            except Exception as exc:
                event(self.log,"acknowledgement_failure",exception=type(exc).__name__,message=str(exc)[:512]); raise
        def scalars(*args,**kwargs):
            try: return original_scalars(*args,**kwargs)
            except Exception as exc:
                event(self.log,"acknowledgement_failure",exception=type(exc).__name__,message=str(exc)[:512]); raise
        db.scalar=scalar; db.scalars=scalars
        def flush(*args,**kwargs):
            try: return original_flush(*args,**kwargs)
            except Exception as exc:
                event(self.log,"acknowledgement_failure",exception=type(exc).__name__,message=str(exc)[:512]); raise
        db.flush=flush
        def commit():
            try: return original()
            except Exception as exc:
                event(self.log,"commit_failure",exception=type(exc).__name__,message=str(exc)[:512]); raise
        db.commit=commit; return db
    def begin(self):
        proxy=self
        class Ctx:
            def __enter__(self): self.db=proxy(); return self.db
            def __exit__(self, typ, value, tb):
                if typ is not None:
                    event(proxy.log,"quarantine_failure",exception=type(value).__name__,message=str(value)[:512])
                    try: self.db.rollback()
                    except Exception: pass
                    self.db.close(); return False
                self.db.commit(); self.db.close(); return False
        return Ctx()

def main():
    url=os.environ["STORY_PG_URL"]; did=os.environ["STORY_DESTINATION_ID"]
    marker=os.environ["STORY_PUBLICATION_RESPONSE_READY"]; release=os.environ["STORY_RELEASE_PUBLICATION_RESPONSE"]
    log=os.environ["STORY_INVOCATION_LOG"]
    engine=create_engine(url,pool_pre_ping=True,connect_args={"connect_timeout":5}); factory=sessionmaker(bind=engine,expire_on_commit=False)
    factory=FactoryProxy(factory,log)
    with factory() as db: db.execute(text("SELECT 1"))
    def request(method, endpoint, token, version, form=None, operation=None, response_metadata=None):
        if operation=="story_photo_upload":
            event(log,"photo_upload",operation=operation); payload={"id":"photo-outage"}
            if response_metadata: response_metadata(payload)
            return payload
        if operation=="story_photo_publish":
            event(log,"story_publish",operation=operation); open(marker,"w",encoding="utf-8").write("ready\n")
            deadline=time.monotonic()+30
            while not os.path.exists(release) and time.monotonic()<deadline: time.sleep(.05)
            if not os.path.exists(release): raise TimeoutError("release marker missing")
            payload={"id":"story-outage","post_id":"provider-outage"}
            if response_metadata: response_metadata(payload)
            return payload
        raise AssertionError("unexpected operation "+str(operation))
    original=fb.publish_photo_story
    def wrapped(*args,**kwargs): kwargs["request"]=request; return original(*args,**kwargs)
    with patch.object(scheduler,"validate_story_asset",return_value=True), patch.object(scheduler.engines,"validate_facebook_page_target",return_value=True), patch.object(scheduler,"validate_story_facebook_target",return_value=None), patch.object(scheduler.engines,"get_facebook_page_access_token",return_value="synthetic"), patch.object(scheduler.engines,"get_facebook_graph_api_version",return_value="v27.0"), patch.object(scheduler.facebook_story_publishing,"publish_photo_story",side_effect=wrapped):
        claim=scheduler.claim_specific(factory,"outage-worker",did)
        if claim is None: raise RuntimeError("worker could not claim destination")
        try: scheduler.execute(factory,claim)
        except Exception as exc:
            event(log,"worker_exception",exception=type(exc).__name__,message=str(exc)[:512],traceback=traceback.format_exc()[-3000:]); raise
    engine.dispose()

if __name__=="__main__": main()
