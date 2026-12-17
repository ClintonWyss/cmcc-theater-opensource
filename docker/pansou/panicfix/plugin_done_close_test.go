package plugin

import (
	"fmt"
	"net/http"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"pansou/config"
	"pansou/model"
)

// Reproduce a live search and its pending-path refresh completing together.
// Both cleanup goroutines must be allowed to signal completion exactly once.
func TestAsyncSearchWithResultConcurrentCleanupDoesNotPanic(t *testing.T) {
	withAppConfig(t, &config.Config{AsyncResponseTimeoutDur: 15 * time.Millisecond})

	const rounds = 512
	release := make(chan struct{})
	started := make(chan struct{}, rounds*2)
	finished := atomic.Int32{}
	var callers sync.WaitGroup
	var searches sync.WaitGroup
	searches.Add(rounds * 2)

	for i := 0; i < rounds; i++ {
		p := NewBaseAsyncPlugin(fmt.Sprintf("cleanup-race-%d", i), 1)
		keyword := fmt.Sprintf("cleanup-race-keyword-%d", i)
		search := func(_ *http.Client, keyword string, _ map[string]interface{}) ([]model.SearchResult, error) {
			started <- struct{}{}
			<-release
			finished.Add(1)
			searches.Done()
			return []model.SearchResult{{UniqueID: keyword, Title: keyword}}, nil
		}
		callers.Add(1)
		go func(p *BaseAsyncPlugin, keyword string) {
			defer callers.Done()
			result, err := p.AsyncSearchWithResult(keyword, search, "", map[string]interface{}{"refresh": true})
			if err != nil {
				t.Errorf("parallel search returned an error: %v", err)
			}
			if result.IsFinal {
				t.Error("blocked search should return the pending result")
			}
		}(p, keyword)
	}

	callers.Wait()
	deadline := time.Now().Add(2 * time.Second)
	for len(started) != rounds*2 && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	if got := len(started); got != rounds*2 {
		close(release)
		searches.Wait()
		t.Fatalf("each request should start a live and background worker: got %d starts", got)
	}

	close(release)
	finishedSearches := make(chan struct{})
	go func() {
		searches.Wait()
		close(finishedSearches)
	}()
	select {
	case <-finishedSearches:
	case <-time.After(5 * time.Second):
		t.Fatal("overlapping search workers did not finish")
	}
	if got := finished.Load(); got != rounds*2 {
		t.Fatalf("all search workers should finish, got %d", got)
	}
}
