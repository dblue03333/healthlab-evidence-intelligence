-- Explicit, separately authorized migration; never executed by the weekly runner.
CREATE SCHEMA healthlab_orchestration;
CREATE TABLE healthlab_orchestration.streams (
 stream_id text PRIMARY KEY, epoch bigint NOT NULL, owner_pid integer NOT NULL,
 lock_key bigint NOT NULL, supervision_sha256 text
);
CREATE TABLE healthlab_orchestration.operations (
 stream_id text NOT NULL REFERENCES healthlab_orchestration.streams,
 operation_id text NOT NULL, pins_sha256 text NOT NULL,
 data jsonb NOT NULL, PRIMARY KEY(stream_id,operation_id)
);
CREATE TABLE healthlab_orchestration.objects (
 sha256 text PRIMARY KEY CHECK(sha256 ~ '^[a-f0-9]{64}$'), content bytea NOT NULL,
 CHECK(encode(sha256(content),'hex')=sha256)
);
CREATE TABLE healthlab_orchestration.attempts (
 stream_id text NOT NULL, operation_id text NOT NULL, attempt_id text NOT NULL,
 status text NOT NULL CHECK(status IN ('started','completed')),
 result_sha256 text REFERENCES healthlab_orchestration.objects,
 reserved_tokens bigint NOT NULL CHECK(reserved_tokens>0),
 reserved_cost bigint NOT NULL CHECK(reserved_cost>0),
 FOREIGN KEY(stream_id,operation_id) REFERENCES healthlab_orchestration.operations,
 PRIMARY KEY(stream_id,operation_id,attempt_id),
 CHECK((status='completed')=(result_sha256 IS NOT NULL))
);
CREATE FUNCTION healthlab_orchestration.immutable_object() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN RAISE EXCEPTION 'orchestration_immutable_object'; END $$;
CREATE TRIGGER immutable_objects BEFORE UPDATE OR DELETE ON healthlab_orchestration.objects
FOR EACH ROW EXECUTE FUNCTION healthlab_orchestration.immutable_object();
CREATE FUNCTION healthlab_orchestration.assert_owner(s text,e bigint,p integer) RETURNS void
LANGUAGE plpgsql SET search_path=pg_catalog,healthlab_orchestration AS $$
DECLARE r healthlab_orchestration.streams%ROWTYPE;
BEGIN
 SELECT * INTO r FROM healthlab_orchestration.streams WHERE stream_id=s FOR UPDATE;
 IF NOT FOUND OR r.epoch<>e OR r.owner_pid<>p OR NOT EXISTS(
  SELECT 1 FROM pg_locks WHERE pid=p AND locktype='advisory' AND granted
   AND classid=(r.lock_key>>32)::oid AND objid=(r.lock_key & 4294967295)::oid
 ) THEN RAISE EXCEPTION 'orchestration_owner_lost'; END IF;
END $$;
REVOKE ALL ON SCHEMA healthlab_orchestration FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA healthlab_orchestration FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA healthlab_orchestration FROM PUBLIC;
