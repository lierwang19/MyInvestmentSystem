import api from '../api'
import { notifyWatchlistChanged } from './holdings'

export const watchlistService = {
  importFile: (file: File, preview = true) => {
    const data = new FormData()
    data.append('file', file)
    const req = api.post('/api/watchlist/import', data, { params: { preview }, timeout: 60000 })
    if (!preview) {
      return req.then((res) => {
        notifyWatchlistChanged()
        return res
      })
    }
    return req
  },
  getItems:      ()                                    => api.get('/api/watchlist'),
  getCodes:      ()                                    => api.get('/api/watchlist/codes'),
  addItem:       (ts_code: string, name: string, note?: string) =>
                   api.post('/api/watchlist', { ts_code, name, note: note || '' }).then((res) => {
                     notifyWatchlistChanged()
                     return res
                   }),
  updateItem:    (itemId: number, data: { note?: string; sort_order?: number }) =>
                   api.put(`/api/watchlist/${itemId}`, data).then((res) => {
                     notifyWatchlistChanged()
                     return res
                   }),
  deleteItem:    (itemId: number)                      => api.delete(`/api/watchlist/${itemId}`).then((res) => {
                     notifyWatchlistChanged()
                     return res
                   }),
  clearRemoved:  ()                                    => api.delete('/api/watchlist/clear-removed').then((res) => {
                     notifyWatchlistChanged()
                     return res
                   }),
}
