-- Runs only in the temporary Neovim process opened by search.
local list = vim.fn.json_decode(vim.fn.readfile(vim.env.SEARCH_READ_LIST)[1])
local pos = tonumber(vim.env.SEARCH_READ_INDEX)
local function visit(next_pos)
  if next_pos < 1 or next_pos > #list then return end
  local item = list[next_pos]
  vim.cmd('edit ' .. vim.fn.fnameescape(item[1]))
  pos = next_pos
  vim.fn.writefile({ tostring(pos) }, vim.env.SEARCH_READ_POSITION)
  if item[2] > 0 then
    local line = math.min(item[2], vim.api.nvim_buf_line_count(0))
    vim.api.nvim_win_set_cursor(0, {line, 0})
    vim.cmd('normal! zvzz')
  end
  local function map(key, fn, desc)
    vim.keymap.set('n', key, fn, {buffer = true, silent = true, desc = desc})
  end
  map(']q', function() visit(pos + 1) end, 'Search next')
  map('[q', function() visit(pos - 1) end, 'Search previous')
  map('q', '<cmd>qall<CR>', 'Resume search')
  vim.api.nvim_echo({{('Search %d/%d   [q previous   ]q next   q resume'):format(pos, #list)}}, false, {})
end
visit(pos)
